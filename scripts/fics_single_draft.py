"""Draft exactly one authorized lecture with original FICS modules. Never email."""
import base64
import json
import os
import re
import sys
import tempfile
from pathlib import Path

ALLOWED = {
    "modelscope": "https://api-inference.modelscope.cn/v1/",
    "deepseek": "https://api.deepseek.com/v1",
}
PUBLIC_KEY = Path(__file__).with_name("fics_single_draft_public.pem")
OUT = Path("draft-out/encrypted-course-draft.json")


def stage(name):
    if not re.fullmatch(r"[a-zA-Z0-9_. -]{1,100}", name):
        raise ValueError("Invalid stage")
    print("FICS_STAGE " + name, file=PROGRESS, flush=True)


def parse_target(raw):
    t = json.loads(raw)
    if set(t) != {"course_id", "sub_id", "title", "date"}:
        raise ValueError("Invalid target fields")
    if not all(isinstance(v, str) for v in t.values()):
        raise ValueError("Invalid target values")
    if not all(re.fullmatch(r"[0-9]{1,12}", t[k]) for k in ("course_id", "sub_id")):
        raise ValueError("Invalid IDs")
    if not t["title"] or len(t["title"]) > 100 or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", t["date"]):
        raise ValueError("Invalid title or date")
    return t


def select_lecture(t, detail):
    if re.sub(r"\s+", "", str(detail.get("title", ""))) != re.sub(r"\s+", "", t["title"]):
        raise RuntimeError("CourseTitleMismatch")
    matches = [v for v in detail["lectures"] if str(v.get("sub_id")) == t["sub_id"]]
    if len(matches) != 1:
        raise RuntimeError("LectureNotUnique")
    lec = matches[0]
    if lec.get("date") != t["date"] or lec.get("has_playback") is not True:
        raise RuntimeError("DateOrPlaybackMismatch")
    return lec


def ordinary_playback(client, t):
    params = {"course_id": t["course_id"], "sub_id": t["sub_id"]}
    base = client.base_url
    res = client.vpn.get(base + "/courseapi/v3/portal-home-setting/get-sub-info", params=params)
    res.raise_for_status()
    if res.json().get("code") != 0:
        return False
    res = client.vpn.get(base + "/courseapi/v2/course-live/search-live-course-list",
                         params={**params, "all": 1, "with_sub_data": 1, "with_room_data": 1, "show_all": 1})
    res.raise_for_status()
    data = res.json()
    rows = [v for v in (data.get("list") or []) if isinstance(v, dict)
            and str(v.get("sub_id")) == t["sub_id"]
            and str(v.get("course_id") or v.get("id")) == t["course_id"]]
    return data.get("code") == 0 and len(rows) == 1 and rows[0].get("can_watch") is True


def restrict_providers(config):
    original = {p["name"]: p for p in config.MODEL_PROVIDERS if p["name"] in ALLOWED}
    if set(original) != set(ALLOWED):
        raise RuntimeError("OriginalProvidersMissing")
    config.MODEL_PROVIDERS = []
    for name, base in ALLOWED.items():
        spec = dict(original[name], default_base_url=base)
        os.environ[spec["base_url_env"]] = base
        config.MODEL_PROVIDERS.append(spec)
    resolved = config.resolve_model_providers()
    if [p["name"] for p in resolved] != list(ALLOWED) or any(p["base_url"] != ALLOWED[p["name"]] for p in resolved):
        raise RuntimeError("ApprovedProviderConfigurationIncomplete")


def seal(payload, public_key, out):
    from Crypto.Cipher import AES, PKCS1_OAEP
    from Crypto.Hash import SHA256
    from Crypto.PublicKey import RSA
    from Crypto.Random import get_random_bytes
    pub = RSA.import_key(public_key.read_bytes())
    if pub.has_private() or pub.size_in_bits() < 3072:
        raise ValueError("Invalid public export key")
    key = get_random_bytes(32)
    cipher = AES.new(key, AES.MODE_GCM)
    cipher.update(b"FICS single lecture draft v1")
    encrypted, tag = cipher.encrypt_and_digest(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    wrapped = PKCS1_OAEP.new(pub, hashAlgo=SHA256).encrypt(key)
    fields = {"wrapped_key": wrapped, "nonce": cipher.nonce, "tag": tag, "ciphertext": encrypted}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"version": 1, **{k: base64.b64encode(v).decode("ascii") for k, v in fields.items()}}),
                   encoding="utf-8")


def run():
    t = parse_target(os.environ["FICS_ONEOFF_TARGET"])
    if not os.path.isdir("/dev/shm"):
        raise RuntimeError("MemoryScratchRequired")
    stage("begin")
    with tempfile.TemporaryDirectory(prefix="fics-oneoff-", dir="/dev/shm") as work:
        os.environ.update(DATA_DIR=work, DB_PATH=str(Path(work) / "one.db"),
                          COURSE_IDS=t["course_id"], USE_OFFICIAL_TRANSCRIPT="0",
                          OFFICIAL_TRANSCRIPT_COURSE_IDS="", TMPDIR=work,
                          SMTP_EMAIL="", SMTP_PASSWORD="", RECEIVER_EMAIL="")
        from main import login_with_retry
        from src.runtime import config
        from src.api.icourse import ICourseClient
        from src.data.database import Database
        from src.ai.transcriber import Transcriber
        from src.ai.summarizer import Summarizer
        from src.runtime.scheduler import Scheduler
        from src.runtime.reporter import Reporter
        from src.pipeline.lecture_runner import LectureRunner
        restrict_providers(config)
        if config.use_official_transcript_for(t["course_id"]):
            raise RuntimeError("OfficialSubtitleFallbackUnexpected")
        stage("providers verified")
        stage("campus login")
        client = ICourseClient(login_with_retry(max_attempts=3))
        stage("campus login complete")
        detail = client.get_course_detail(t["course_id"])
        lecture = select_lecture(t, detail)
        if not ordinary_playback(client, t):
            raise RuntimeError("OrdinaryPlaybackNotAuthorized")
        stage("target and playback verified")

        class TimedTranscriber(Transcriber):
            segments = None
            def transcribe_tail(self, *args, **kwargs):
                stage("recording ASR started")
                ret = super().transcribe_tail(*args, **kwargs)
                self.segments = ret[1]
                stage("recording ASR complete")
                return ret

        class DraftSummarizer(Summarizer):
            def summarize(self, title, content):
                stage("approved provider summary started")
                ret = super().summarize(title, content)
                stage("approved provider summary complete")
                return ret

        class DraftReporter(Reporter):
            def ocr_progress_start(self, sub_id, total):
                stage("PPT OCR started")
                return super().ocr_progress_start(sub_id, total)

        db = Database()
        db.upsert_course(t["course_id"], detail["title"], detail["teacher"])
        db.insert_lecture(t["sub_id"], t["course_id"], lecture["sub_title"], lecture["date"])
        reporter = DraftReporter()
        scheduler = Scheduler(reporter=reporter)
        transcriber = TimedTranscriber()
        runner = LectureRunner(client, db, scheduler, transcriber, DraftSummarizer(), reporter)
        failure = None
        try:
            stage("original pipeline started")
            runner.prefetch_first(t["course_id"], t["sub_id"])
            runner.run(t["course_id"], detail["title"], lecture, next_info=None)
        except Exception as e:
            failure = type(e).__name__
        finally:
            scheduler.shutdown()
        row = db.get_lecture(t["sub_id"])
        pages = db.get_done_ppt_pages(t["sub_id"])
        if not row or row["course_id"] != t["course_id"]:
            raise RuntimeError("OutputTargetMismatch")
        if row.get("transcript"):
            payload = {
                "course_id": t["course_id"], "sub_id": t["sub_id"], "course_title": detail["title"],
                "lecture_title": lecture["sub_title"], "date": lecture["date"], "teacher": detail["teacher"],
                "transcript_source": "recording_asr", "transcript": row["transcript"],
                "transcript_segments": transcriber.segments or [],
                "ppt_ocr": pages, "summary": row.get("summary"), "summary_model": row.get("summary_model"),
                "draft_recipient": os.environ.get("FICS_DRAFT_RECIPIENT", ""),
                "error_type": failure, "email_sent": False,
            }
            seal(payload, PUBLIC_KEY, OUT)
            stage("encrypted draft ready")
        db.conn.close()
        if failure or not row.get("transcript") or not row.get("summary"):
            stage("pipeline incomplete")
            raise RuntimeError("TargetIncomplete")
        if not transcriber.segments:
            stage("recording timestamps missing")
        stage("complete")


if __name__ == "__main__":
    PROGRESS = os.fdopen(3, "w", buffering=1)
    try:
        run()
    except Exception as error:
        stage("safe failure " + type(error).__name__)
        sys.exit(1)
