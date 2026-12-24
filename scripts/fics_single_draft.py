"""Draft exactly one authorized lecture with original FICS modules. Never email."""
import base64
import json
import os
import re
import sys
import tempfile
import subprocess
import time
from urllib.parse import urlparse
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


def ordinary_playback_info(client, t):
    params = {"course_id": t["course_id"], "sub_id": t["sub_id"]}
    base = client.base_url
    res = client.vpn.get(base + "/courseapi/v3/portal-home-setting/get-sub-info", params=params)
    res.raise_for_status()
    sub = res.json()
    if sub.get("code") != 0:
        return None
    res = client.vpn.get(base + "/courseapi/v2/course-live/search-live-course-list",
                         params={**params, "all": 1, "with_sub_data": 1, "with_room_data": 1, "show_all": 1})
    res.raise_for_status()
    data = res.json()
    rows = [v for v in (data.get("list") or []) if isinstance(v, dict)
            and str(v.get("sub_id")) == t["sub_id"]
            and str(v.get("course_id") or v.get("id")) == t["course_id"]]
    if data.get("code") != 0 or len(rows) != 1 or rows[0].get("can_watch") is not True:
        return None
    content = rows[0].get("sub_content") or {}
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            content = {}
    playback = content.get("save_playback") if isinstance(content, dict) else None
    primary = playback.get("contents") if isinstance(playback, dict) else None
    return {"sub_info": sub.get("data") or {}, "primary": primary if safe_player_url(primary) else None}


def ordinary_playback(client, t):
    return ordinary_playback_info(client, t) is not None


def safe_player_url(url):
    if not isinstance(url, str) or not url or any(c in url for c in "\r\n"):
        return False
    try:
        parsed = urlparse(url)
        return (parsed.scheme in {"https", "http"} and bool(parsed.hostname)
                and not parsed.username and not parsed.password
                and parsed.port in {None, 80, 443})
    except ValueError:
        return False


def default_open_source(client, info):
    # Match FICS's ordinary preview preference, but do NOT use any hidden
    # review-gate or get-sub-detail fallback, even after a normal authorization.
    now = info.get("now")
    if isinstance(now, str):
        try:
            now = int(now)
        except ValueError:
            now = None
    vlist = info.get("video_list") or {}
    if isinstance(vlist, dict):
        for row in vlist.values():
            url = row.get("preview_url") if isinstance(row, dict) else None
            if safe_player_url(url) and url.endswith(".mp4"):
                return client.sign_video_url(url, now=now)
    playurl = info.get("playurl") or {}
    if isinstance(playurl, dict):
        for key, url in playurl.items():
            if key != "now" and safe_player_url(url) and url.endswith(".mp4"):
                return client.sign_video_url(url, now=now)
    return None


def safe_stream_params(client, source, target):
    if not safe_player_url(source):
        raise RuntimeError("UnsafePlayerURL")
    from src.api.webvpn import get_vpn_url
    # Preserve an already-wrapped ordinary player URL rather than double wrapping.
    if urlparse(source).hostname == "webvpn.fudan.edu.cn":
        wrapped = source
        _, headers = client.get_stream_params(client.base_url)
    else:
        wrapped, headers = client.get_stream_params(source)
    if urlparse(wrapped).scheme != "https" or urlparse(wrapped).hostname != "webvpn.fudan.edu.cn":
        raise RuntimeError("UnexpectedStreamDestination")
    referer = get_vpn_url(client.base_url + "/livingroom?course_id=" +
                         target["course_id"] + "&sub_id=" + target["sub_id"] + "&tenant_code=222")
    return wrapped, headers + "Referer: " + referer + "\r\n"


def probe_audio(client, source, target):
    if not safe_player_url(source):
        return {"has_audio": False, "decode_ok": False, "duration_s": None}
    url, headers = safe_stream_params(client, source, target)
    result = {"has_audio": False, "decode_ok": False, "duration_s": None}
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-rw_timeout", "15000000",
                            "-headers", headers, "-i", url, "-select_streams", "a:0",
                            "-show_entries", "stream=codec_type,duration:format=duration", "-of", "json"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=45)
        if p.returncode == 0:
            obj = json.loads(p.stdout)
            streams = obj.get("streams") or []
            result["has_audio"] = any(s.get("codec_type") == "audio" for s in streams)
            dur = (streams[0].get("duration") if streams else None) or (obj.get("format") or {}).get("duration")
            try:
                f = float(dur)
                if 0 < f < 86400:
                    result["duration_s"] = round(f)
            except (ValueError, TypeError, OverflowError):
                pass
    except (subprocess.TimeoutExpired, ValueError, OSError):
        pass
    # Decode just eight seconds into memory, never save or upload raw audio.
    try:
        p = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                            "-rw_timeout", "15000000", "-headers", headers, "-i", url,
                            "-t", "8", "-map", "0:a:0", "-vn", "-ar", "16000", "-ac", "1",
                            "-f", "f32le", "pipe:1"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=60)
        result["decode_ok"] = p.returncode == 0 and len(p.stdout) >= 64000
        if result["decode_ok"]:
            result["has_audio"] = True
    except (subprocess.TimeoutExpired, ValueError, OSError):
        pass
    return result


def report_probe(label, result):
    stage(label + " audio " + ("present" if result["has_audio"] else "not confirmed"))
    stage(label + " decode " + ("ok" if result["decode_ok"] else "not confirmed"))
    if result["duration_s"] is not None:
        stage(label + " duration " + str(result["duration_s"]) + " seconds")


def login_transient_only(original):
    # Keep the original FICS maximum, but never retry explicit refusals, MFA
    # requirements, account lockouts or an unknown non-network error.
    import inspect
    import requests
    maximum = min(10, int(inspect.signature(original).parameters["max_attempts"].default))
    for attempt in range(maximum):
        try:
            return original(max_attempts=1)
        except Exception as exc:
            transient = (isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError))
                         or (type(exc) is RuntimeError and str(exc) == "WebVPN session cold — re-login needed"))
            if not transient or attempt + 1 == maximum:
                raise
            stage("campus transient retry")
            time.sleep(5)
    raise RuntimeError("LoginLimit")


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
        client = ICourseClient(login_transient_only(login_with_retry))
        stage("campus login complete")
        detail = client.get_course_detail(t["course_id"])
        lecture = select_lecture(t, detail)
        opened = ordinary_playback_info(client, t)
        if opened is None:
            raise RuntimeError("OrdinaryPlaybackNotAuthorized")
        stage("target and playback verified")
        try:
            camera = default_open_source(client, opened["sub_info"])
            default_check = probe_audio(client, camera, t)
        except Exception:
            default_check = {"has_audio": False, "decode_ok": False, "duration_s": None}
        report_probe("default preview", default_check)
        # Reconfirm ordinary player permission and refresh its authorized URL.
        fresh = ordinary_playback_info(client, t)
        if fresh is None:
            raise RuntimeError("OrdinaryPlaybackNotAuthorized")
        primary = fresh["primary"]
        primary_check = probe_audio(client, primary, t)
        report_probe("official primary", primary_check)
        if not primary_check["decode_ok"]:
            stage("no confirmed official audio stop")
            return False
        stage("official audio source selected")
        stream_url, stream_headers = safe_stream_params(client, primary, t)

        def exact_video(course_id, sub_id):
            if str(course_id) != t["course_id"] or str(sub_id) != t["sub_id"]:
                raise RuntimeError("TargetScopeViolation")
            return primary

        def exact_stream(url):
            if url != primary:
                raise RuntimeError("UnexpectedMediaSource")
            return stream_url, stream_headers

        client.get_video_url = exact_video
        client.get_stream_params = exact_stream

        class TimedTranscriber(Transcriber):
            segments = None
            def transcribe_tail(self, *args, **kwargs):
                stage("recording ASR started")
                try:
                    ret = super().transcribe_tail(*args, **kwargs)
                    self.segments = ret[1]
                    stage("recording ASR complete")
                    return ret
                except Exception as exc:
                    stage("ASR failure " + type(exc).__name__)
                    for attr in ("actual_duration", "expected_duration"):
                        value = getattr(exc, attr, None)
                        if isinstance(value, (int, float)) and 0 <= value < 86400:
                            stage(attr.replace("_", " ") + " " + str(round(value)) + " seconds")
                    raise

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
        return True


if __name__ == "__main__":
    PROGRESS = os.fdopen(3, "w", buffering=1)
    try:
        if not run():
            sys.exit(2)
    except Exception as error:
        stage("safe failure " + type(error).__name__)
        sys.exit(1)
