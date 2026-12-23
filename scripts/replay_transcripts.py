"""Targeted recording replay with isolated results and an encrypted rollback snapshot."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
MANIFEST = Path(__file__).with_name("official_replay_targets.json")
SOURCE_NOTICE = "【资料来源：课堂录音ASR重转写】\n"


def git(*args, **kwargs):
    kwargs.setdefault("stderr", subprocess.PIPE)
    return subprocess.check_output(["git", *args], **kwargs).decode().strip()


def targets():
    rows = json.loads(MANIFEST.read_text(encoding="utf-8"))
    keys = {(x["course_id"], x["sub_title"], x["date"]) for x in rows}
    if len(rows) != 47 or len(keys) != 47:
        raise ValueError("Expected 47 distinct replay targets")
    if any(not str(x["course_id"]).isdigit() for x in rows):
        raise ValueError("Invalid course ID")
    return rows


def wait_for_checks():
    for _ in range(60):
        raw = subprocess.check_output([
            "gh", "run", "list", "--repo", os.environ["GITHUB_REPOSITORY"],
            "--workflow", "check.yml", "--limit", "50", "--json", "databaseId,status",
        ])
        active = [r for r in json.loads(raw) if r["status"] != "completed"]
        if not active:
            return
        print(f"Waiting for {len(active)} existing daily check(s)", flush=True)
        time.sleep(30)
    raise TimeoutError("An earlier daily check is still running")


def fetch_state(output):
    output.mkdir(parents=True, exist_ok=True)
    git("fetch", "--depth=1", "origin", "+refs/heads/data:refs/remotes/origin/data")
    sha = git("rev-parse", "refs/remotes/origin/data")
    names = git("ls-tree", "-r", "--name-only", sha).splitlines()
    selected = [p for p in names if p == "data/icourse-index.enc" or p.startswith("data/shards/")]
    if "data/icourse-index.enc" not in selected:
        raise ValueError("Expected the existing sharded database")
    for name in selected:
        relative = Path(name).relative_to("data")
        if ".." in relative.parts:
            raise ValueError("Unexpected data path")
        dest = output / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(subprocess.check_output(["git", "show", f"{sha}:{name}"]))
    (output / "source-commit.txt").write_text(sha, encoding="utf-8")
    return sha


def password():
    from src.data.crypto_box import derive_new_password
    return derive_new_password(os.environ["STUID"], os.environ["UISPSW"])


def decode(source, dest):
    from src.data.sharder import load_index, reassemble_database
    dest.parent.mkdir(parents=True, exist_ok=True)
    pw = password()
    index = load_index(str(source / "icourse-index.enc"), pw)
    reassemble_database(index, str(source / "shards"), str(dest), pw)


def encode(database, dest):
    from src.data.sharder import shard_database
    dest.mkdir(parents=True, exist_ok=True)
    shard_database(str(database), str(dest), password())


def resolve(source, target):
    source.row_factory = sqlite3.Row
    rows = source.execute(
        "SELECT l.*, c.title AS course_title, c.teacher FROM lectures l "
        "JOIN courses c USING(course_id) WHERE l.course_id=? AND l.sub_title=?",
        (target["course_id"], target["sub_title"]),
    ).fetchall()
    if len(rows) > 1 and target.get("preferred_sub_id"):
        rows = [r for r in rows if str(r["sub_id"]) == str(target["preferred_sub_id"])]
    if len(rows) != 1 or rows[0]["date"] != target["date"]:
        raise ValueError("Target lecture ownership/title/date is ambiguous")
    return dict(rows[0])


def stage_lecture(source, dest, row, *, reset=True):
    from src.data.database import Database
    db = Database(str(dest))
    db.upsert_course(row["course_id"], row["course_title"], row["teacher"])
    columns = [r[1] for r in db.conn.execute("PRAGMA table_info(lectures)")]
    values = {c: row.get(c) for c in columns}
    if reset:
        values.update(transcript=None, summary=None, processed_at=None,
                      error_msg=None, error_stage=None, error_count=0)
    with db.conn:
        db.conn.execute(
            f"INSERT INTO lectures ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
            [values[c] for c in columns],
        )
        ppt_columns = [r[1] for r in db.conn.execute("PRAGMA table_info(ppt_pages)")]
        for page in source.execute("SELECT * FROM ppt_pages WHERE sub_id=?", (row["sub_id"],)):
            db.conn.execute(
                f"INSERT INTO ppt_pages ({','.join(ppt_columns)}) "
                f"VALUES ({','.join('?' for _ in ppt_columns)})",
                [page[c] for c in ppt_columns],
            )
    return db


def completed_receipt(connection, row, index):
    """Resume this one-time batch only from an explicitly published ASR receipt."""
    entry = connection.execute("SELECT value FROM meta WHERE key=?",
                               ("recording_replay:" + row["sub_id"],)).fetchone()
    if not entry:
        return None
    result = json.loads(entry[0])
    if (result.get("source") == "recording_asr" and result.get("status") == "success"
            and result.get("target_index") == index and result.get("sub_id") == row["sub_id"]
            and row.get("transcript", "").startswith(SOURCE_NOTICE)
            and row.get("summary") and row.get("processed_at") == result.get("processed_at")):
        return result
    return None


def replay(index, snapshot, output):
    target = targets()[index]
    output.mkdir(parents=True, exist_ok=True)
    result = {"target_index": index, **target, "status": "failed", "source": "recording_asr"}
    db = None
    scheduler = None
    transcriber = None
    stage_path = Path("work") / str(index) / "stage.db"
    try:
        source_path = stage_path.with_name("source.db")
        decode(snapshot, source_path)
        with closing(sqlite3.connect(source_path)) as original:
            row = resolve(original, target)
            result["sub_id"] = row["sub_id"]
            result["previous_transcript_chars"] = len(row.get("transcript") or "")
            result["previous_summary_chars"] = len(row.get("summary") or "")
            receipt = completed_receipt(original, row, index)
            if receipt is not None:
                db = stage_lecture(original, stage_path, row, reset=False)
                db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                encode(stage_path, output / "encrypted")
                result.update(receipt, reused_recording=True)
                print(f"[Replay] REUSED completed recording index={index}, sub_id={row['sub_id']}")
                return 0
            db = stage_lecture(original, stage_path, row)

        from main import login_with_retry, _check_session
        from src.api.icourse import ICourseClient
        from src.ai.summarizer import Summarizer
        from src.ai.transcriber import Transcriber
        from src.pipeline.lecture_runner import LectureRunner
        from src.runtime.reporter import Reporter
        from src.runtime.scheduler import Scheduler

        reporter = Reporter()
        transcriber = Transcriber()
        scheduler = Scheduler(reporter)
        client = ICourseClient(login_with_retry())
        _check_session(client)
        runner = LectureRunner(client, db, scheduler, transcriber, Summarizer(),
                               reporter, recording_only=True)
        runner.prefetch_first(row["course_id"], row["sub_id"])
        summary = runner.run(row["course_id"], row["course_title"], row)
        updated = db.get_lecture(row["sub_id"])
        if not summary or not updated.get("transcript") or not transcriber._last_segments:
            raise RuntimeError("RecordingReplayDidNotComplete")
        if transcriber._last_duration <= 0:
            raise RuntimeError("NoRecordingDuration")
        result.update(
            status="success", transcript_chars=len(updated["transcript"]),
            summary_chars=len(summary), segments=len(transcriber._last_segments),
            audio_seconds=round(transcriber._last_duration, 2),
            media_seconds=transcriber._media_duration,
            processed_at=updated["processed_at"], summary_model=updated["summary_model"],
        )
        with db.conn:
            db.conn.execute(
                "UPDATE lectures SET transcript=?, summary=? WHERE sub_id=?",
                (SOURCE_NOTICE + updated["transcript"],
                 "### 资料来源\n本节依据课堂录音ASR与PPT重新生成。\n\n" + summary,
                 row["sub_id"]),
            )
        db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        encode(stage_path, output / "encrypted")
        print(f"[Replay] SUCCESS index={index}, sub_id={row['sub_id']}, "
              f"audio={result['audio_seconds']}s, chars={result['transcript_chars']}", flush=True)
    except Exception as exc:
        result["error_type"] = type(exc).__name__
        # Keep a recovered ASR encrypted even if the summary provider failed.
        if db is not None and transcriber is not None and transcriber._last_segments:
            try:
                db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                encode(stage_path, output / "asr-checkpoint")
                result["asr_checkpoint"] = True
            except Exception:
                pass
        print(f"[Replay] FAILED index={index}: {type(exc).__name__}; previous result retained",
              flush=True)
    finally:
        if scheduler is not None:
            scheduler.shutdown()
        if db is not None:
            db.conn.close()
        (output / "result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8",
        )
    return 0 if result["status"] == "success" else 1


def apply_success(connection, patch, result):
    """Replace only the successful target; preserve current email/history fields."""
    if result.get("status") != "success" or result.get("source") != "recording_asr":
        raise ValueError("Not a completed recording replay")
    target = targets()[result["target_index"]]
    connection.row_factory = sqlite3.Row
    current = resolve(connection, target)
    with closing(sqlite3.connect(patch)) as candidate:
        fresh = resolve(candidate, target)
        if fresh["sub_id"] != current["sub_id"] or fresh["sub_id"] != result["sub_id"]:
            raise ValueError("Sub-ID changed since snapshot")
        if not fresh.get("transcript", "").startswith(SOURCE_NOTICE) or not fresh.get("summary"):
            raise ValueError("Recording source marker missing")
        # An intentionally newer result must never be replaced with this run's older result.
        if str(current.get("processed_at") or "") > str(fresh["processed_at"]):
            raise ValueError("A newer lecture result is already present")
        connection.execute(
            "UPDATE lectures SET transcript=?,summary=?,summary_model=?,processed_at=?,"
            "error_msg=NULL,error_stage=NULL,error_count=0 WHERE sub_id=?",
            (fresh["transcript"], fresh["summary"], fresh["summary_model"],
             fresh["processed_at"], fresh["sub_id"]),
        )
        connection.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)",
            ("recording_replay:" + fresh["sub_id"],
             json.dumps(result, ensure_ascii=False)),
        )


def commit_state(encrypted, parent):
    """Fast-forward data atomically; reject any intervening writer."""
    with tempfile.TemporaryDirectory(prefix="icourse-index-") as temp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index")}
        git("read-tree", parent, env=env)
        old = git("ls-tree", "-r", "--name-only", parent).splitlines()
        for path in old:
            if path == "data/icourse-index.enc" or path.startswith("data/shards/"):
                git("update-index", "--force-remove", "--", path, env=env)
        for file in sorted(encrypted.rglob("*")):
            if not file.is_file():
                continue
            rel = file.relative_to(encrypted).as_posix()
            blob = git("hash-object", "-w", str(file))
            git("update-index", "--add", "--cacheinfo", "100644", blob, "data/" + rel, env=env)
        tree = git("write-tree", env=env)
        commit = git("-c", "user.name=github-actions[bot]",
                     "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                     "commit-tree", tree, "-p", parent, "-m", "Update selected lectures from recording replay")
        git("push", "origin", commit + ":refs/heads/data")
        return commit


def publish(artifacts, output):
    expected = targets()
    found = {}
    for file in artifacts.rglob("result.json"):
        result = json.loads(file.read_text(encoding="utf-8"))
        index = result["target_index"]
        if index in found or not 0 <= index < len(expected):
            raise ValueError("Duplicate or invalid target artifact")
        found[index] = (file.parent, result)
    results = [found[i][1] if i in found else
               {"target_index": i, **t, "status": "missing"} for i, t in enumerate(expected)]
    output.mkdir(parents=True, exist_ok=True)
    successful = [(folder, result) for folder, result in found.values()
                  if result.get("status") == "success"]
    commit = None
    if successful:
        # Checkpoint before any remote mutation. Failure leaves all original data intact.
        with tempfile.TemporaryDirectory(prefix="icourse-publish-") as temp:
            temp = Path(temp)
            parent = fetch_state(temp / "state")
            decode(temp / "state", temp / "current.db")
            with closing(sqlite3.connect(temp / "current.db")) as current, current:
                for n, (folder, result) in enumerate(successful):
                    patch = temp / f"patch-{n}.db"
                    decode(folder / "encrypted", patch)
                    apply_success(current, patch, result)
            encode(temp / "current.db", temp / "published")
            commit = commit_state(temp / "published", parent)
    report = {
        "total": len(expected), "succeeded": len(successful),
        "failed_or_missing": len(expected) - len(successful),
        "data_commit": commit, "results": results,
    }
    (output / "replay-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    lines = ["# 47节录音重跑结果", "",
             f"成功：{len(successful)}；失败或未执行：{len(expected)-len(successful)}。", "",
             "|课程|课次|状态|转写字数|", "|---|---|---|---:|"]
    for r in results:
        lines.append(f"|{r['course_title']}|{r['sub_title']}|{r['status']}|"
                     f"{r.get('transcript_chars', '')}|")
    (output / "replay-report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "results"}))
    return 0 if len(successful) == len(expected) else 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["plan", "fetch-state", "replay", "publish", "wait-checks"])
    parser.add_argument("--index", type=int)
    parser.add_argument("--snapshot", type=Path, default=Path("snapshot"))
    parser.add_argument("--output", type=Path, default=Path("replay-output"))
    parser.add_argument("--artifacts", type=Path, default=Path("artifacts"))
    args = parser.parse_args()
    if args.command == "plan":
        matrix = [{"index": i} for i in range(len(targets()))]
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write("matrix=" + json.dumps({"include": matrix}) + "\n")
        print(f"Selected {len(matrix)} recording replay targets")
    elif args.command == "wait-checks":
        wait_for_checks()
    elif args.command == "fetch-state":
        print("Snapshot commit: " + fetch_state(args.output))
    elif args.command == "replay":
        return replay(args.index, args.snapshot, args.output)
    else:
        return publish(args.artifacts, args.output)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # Never put subprocess arguments or credential-derived values into logs.
        print(f"Replay command failed: {type(exc).__name__}", file=sys.stderr)
        sys.exit(1)
