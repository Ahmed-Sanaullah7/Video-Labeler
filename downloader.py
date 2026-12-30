"""Video Downloader: fetch videos into one folder from a spreadsheet, a channel or keyword searches.

For a spreadsheet (.xlsx/.xls/.csv) the page picks the columns holding the
links and the file names; a channel link lists the whole channel; searches list
the top results of each line. download_engine does the work (yt-dlp for YouTube
and other sites, a plain HTTP download for direct file links). Videos already in
the output folder are skipped, so a run can be repeated after adding rows.
"Only reuse-allowed videos" keeps only videos licensed CC BY, CC BY-SA or CC0.
Every run writes _download_report.csv and report.txt into the output folder.

The browser extension (browser-extension/) sends videos playing in the browser to
/grab. Its Download button leaves the choice to the app, which comes to the front and
asks: video or audio only? (/asks). Its menus say which. Either way the video is
downloaded at once into the page's output folder with its other settings, or as soon as
the download running now ends.
"""

from __future__ import annotations

import csv
import dataclasses
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from flask import Blueprint, abort, jsonify, request

import download_engine as engine
from common import APP_DIR, find_ffmpeg, load_config, update_config

bp = Blueprint("downloader", __name__, url_prefix="/api/download")
lock = threading.Lock()

QUALITIES = {"best", "2160", "1440", "1080", "720", "480", "360"}
BROWSERS = {"chrome", "edge", "firefox", "brave", "opera", "vivaldi", "chromium"}
SOURCES = ("sheet", "links", "channel", "search")
MAX_WORKERS = 8
MAX_PER_QUERY = 500
MAX_LOG = 4000  # lines kept for the activity log
# Every video's status in the runs started from the page, kept in the output folder as they go:
# after the app closes (or is closed mid-run), the list shows what's done and Resume goes on.
STATE_FILE = "_download_state.json"
STATE_KEYS = ("row", "url", "name", "title", "clip", "folder", "status", "path", "size", "duration", "detail", "license")
STATE_EVERY = 2.0  # seconds between writes while a run goes on
EXTENSION_DIR = APP_DIR / "browser-extension"
# The extension's id, fixed by the "key" in browser-extension/manifest.json.
EXTENSION_ID = "pjajididmgcahojcmecnldjemggapfhp"
DEFAULTS = {"quality": "1080", "workers": 3, "retries": 3, "timeout": 60, "h264": False, "playlists": False,
            "cookies": "", "limit": 0, "reuse_only": False, "media": "video", "audio_format": "m4a"}


def clean_options(raw: dict) -> dict:
    """Validate the download settings from the page."""
    quality = str(raw.get("quality") or DEFAULTS["quality"])
    if quality not in QUALITIES:
        raise ValueError("Pick a quality from the list.")
    cookies = str(raw.get("cookies") or "")
    if cookies and cookies not in BROWSERS:
        raise ValueError("Pick a browser from the list, or Not needed.")
    audio_format = str(raw.get("audio_format") or DEFAULTS["audio_format"])
    if audio_format not in engine.AUDIO_FORMATS:
        raise ValueError("Pick an audio format from the list.")
    return {
        "quality": quality,
        "workers": min(MAX_WORKERS, max(1, int(raw.get("workers") or DEFAULTS["workers"]))),
        "retries": min(20, max(1, int(raw.get("retries") or DEFAULTS["retries"]))),
        "timeout": min(600, max(10, int(raw.get("timeout") or DEFAULTS["timeout"]))),
        "h264": bool(raw.get("h264")),
        "playlists": bool(raw.get("playlists")),
        "cookies": cookies,
        "limit": max(0, int(raw.get("limit") or 0)),
        "reuse_only": bool(raw.get("reuse_only")),
        "media": "audio" if raw.get("media") == "audio" else "video",
        "audio_format": audio_format,  # kept while saving video, for the next time audio is picked
    }


def clean_source(data: dict) -> dict:
    """Where the videos come from: a sheet, pasted links, a channel link, or searches (one per line)."""
    source = data.get("source") or "sheet"
    if source not in SOURCES:
        raise ValueError("Pick Sheet, Links, Channel or Search.")
    tabs = [tab for tab in engine.CHANNEL_TABS if tab in (data.get("tabs") or [])]
    queries = [line.strip() for line in str(data.get("queries") or "").splitlines() if line.strip()]
    links = [line.strip() for line in str(data.get("links") or "").splitlines() if line.strip()]
    return {
        "source": source,
        "links": links,
        "channel": str(data.get("channel") or "").strip(),
        "tabs": tabs,
        "queries": queries,
        "per_query": min(MAX_PER_QUERY, max(1, int(data.get("per_query") or 50))),
    }


def make_spec(data: dict, options: dict, output: Path | None = None) -> engine.JobSpec:
    """The engine's JobSpec for the source and settings the page chose."""
    src = clean_source(data)
    if src["source"] == "links":
        if not src["links"]:
            raise engine.JobError("Paste at least one video link, one per line.")
        spec = engine.JobSpec(source="links", links=tuple(src["links"]))
    elif src["source"] == "channel":
        if not src["channel"]:
            raise engine.JobError("Paste a channel link, e.g. https://www.youtube.com/@name.")
        if not src["tabs"]:
            raise engine.JobError("Tick at least one of Videos, Live and Shorts.")
        spec = engine.JobSpec(source="channel", channel=src["channel"], channel_tabs=tuple(src["tabs"]))
    elif src["source"] == "search":
        if not src["queries"]:
            raise engine.JobError("Type what to search for, one search per line.")
        spec = engine.JobSpec(source="search", queries=tuple(src["queries"]), per_query=src["per_query"])
    else:
        file = (data.get("file") or "").strip().strip('"')
        if not file:
            raise engine.JobError("Please pick the spreadsheet with the video links.")
        spec = engine.JobSpec(
            excel=Path(file),
            sheet=data.get("sheet") or 0,
            # None: let the engine work the column out. NO_COLUMN: name the files after the video titles.
            url_column=data.get("url_column") or None,
            name_column=engine.NO_COLUMN if data.get("name_column") == "-" else data.get("name_column") or None,
            folder_column=data.get("folder_column") or None,  # None: everything in the output folder itself
        )
    spec.limit = options["limit"] or None
    spec.reuse_only = options["reuse_only"]  # a search uses YouTube's Creative Commons filter for it
    spec.cookies_from_browser = options["cookies"] or None  # listing a channel may need them too
    spec.timeout = options["timeout"]
    if output is not None:
        spec.output = output
        spec.quality = options["quality"]
        spec.workers = options["workers"]
        spec.retries = options["retries"]
        spec.timeout = options["timeout"]
        spec.h264 = options["h264"]
        spec.audio = options["audio_format"] if options["media"] == "audio" else ""
        spec.playlists = options["playlists"]
    return spec


def listed_scan(data: dict) -> engine.Scan:
    """The list the page showed: the run downloads exactly these videos.

    Always for a channel or search: listing again would cost time and requests, and
    could give a different list (search results change, and the Creative Commons filter
    depends on when the box was ticked). And for Resume / Retry, from any source: the
    rows keep their numbers and sheet names, so files are named as in the first run.
    """
    rows = []
    for item in data.get("rows") or []:
        url = str(item.get("url") or "").strip() if isinstance(item, dict) else ""
        if url.startswith(("http://", "https://")):
            number = int(item.get("row") or 0) or len(rows) + 1
            rows.append(engine.VideoRow(number, url, str(item.get("name") or "") or None,
                                        title=str(item.get("title") or ""), clip=engine.parse_clip(item.get("clip")),
                                        folder=engine.folder_name(item.get("folder"))))
    if not rows:
        raise engine.JobError("Click Find videos first.")
    return engine.Scan([], "", None, rows, False)


def default_output(file: str) -> Path:
    """A downloads folder next to the spreadsheet."""
    return Path(file.strip().strip('"')).resolve().parent / "downloads"


def write_state(folder: Path, state: dict) -> None:
    try:
        path = folder / STATE_FILE
        partial = path.with_name("~" + STATE_FILE)
        partial.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        partial.replace(path)
    except OSError:
        pass  # the next write tries again; the files on disk still tell what's done


def read_state(folder: Path) -> dict:
    """The last runs' statuses in a folder: {"saved", "source", "rows"}. From STATE_FILE, or for a
    folder from before it existed, the last run's report (no sheet names, no source)."""
    try:
        state = json.loads((folder / STATE_FILE).read_text(encoding="utf-8"))
        if isinstance(state.get("rows"), list):
            return state
    except (OSError, ValueError, AttributeError):
        pass
    report = folder / engine.REPORT_CSV
    rows = []
    try:
        with report.open(newline="", encoding="utf-8") as handle:
            for record in csv.DictReader(handle):
                try:
                    rows.append({
                        "row": int(record["row"]), "url": record["url"], "name": "", "title": record.get("title") or "",
                        "status": record["status"], "path": record.get("file") or "",
                        "size": int(record.get("size_bytes") or 0), "duration": float(record.get("runtime_seconds") or 0),
                        "detail": record.get("detail") or "", "license": record.get("license") or "",
                    })
                except (KeyError, ValueError):
                    continue
        saved = datetime.fromtimestamp(report.stat().st_mtime).isoformat(timespec="seconds")
    except (OSError, csv.Error):
        return {"saved": "", "source": "", "rows": []}
    return {"saved": saved, "source": "", "rows": rows}


class PageEvents(engine.Events):
    """Keeps what the engine reports, for the page to poll."""

    def __init__(self, job: DownloadJob):
        self.job = job

    def log(self, message: str) -> None:
        self.job.add_log(message)

    def row_started(self, item) -> None:
        self.job.update_row(item.row_number, status="downloading")

    def row_progress(self, row_number, done, total, speed, filename) -> None:
        self.job.update_row(row_number, status="downloading", done=done, total=total, speed=speed)

    def row_finished(self, result: engine.Result) -> None:
        # A channel or search row already shows its listed title; keep it when the result has none.
        title = {"title": result.title} if result.title else {}
        self.job.update_row(result.row_number, status=result.status, detail=" ".join(result.detail.split()),
                            path=result.path, size=result.size, duration=result.duration, speed=0.0,
                            license=result.license,
                            finished=result.status == "downloaded", **title)


class DownloadJob:
    """Downloads every row of the list in a background thread.

    `scan` is the list the page showed (a channel's videos or search results), so
    the run downloads exactly that; without it the source is read again (a sheet, pasted links).
    """

    def __init__(self, spec: engine.JobSpec, scan: engine.Scan | None = None, only: set[int] | None = None,
                 browser: bool = False):
        global job_serial
        job_serial += 1
        self.id = job_serial  # tells the page a new download started, e.g. one from the browser
        self.browser = browser  # videos sent from the browser extension
        self.spec = spec
        self.scan = scan
        self.only = only  # Resume / Retry: just these row numbers of the list
        self.cancel = threading.Event()
        self.rows: dict[int, dict] = {}
        self.rev = 0  # bumped on every row change, so the page only fetches what changed
        self.log: list[str] = []
        self.log_start = 0  # index of self.log[0] in the whole log (old lines are dropped)
        self.running = True
        self.error: str | None = None
        self.summary: dict | None = None
        self.folder = str(spec.output.resolve())
        self.ffmpeg = False
        self.started = time.monotonic()
        self.elapsed = 0.0
        self.data_lock = threading.Lock()
        self.record = not browser  # the list's progress goes to STATE_FILE (videos from the browser aren't a list)
        self.kept: dict[int, dict] = {}  # a Resume or Retry: the rest of the list, as recorded before
        self.saved_at = 0.0
        self.state_lock = threading.Lock()
        threading.Thread(target=self._run, daemon=True).start()

    def save_state(self, force: bool = False):
        """Write every video's status to STATE_FILE: at most every STATE_EVERY seconds, unless forced."""
        if not self.record or (not force and time.monotonic() - self.saved_at < STATE_EVERY):
            return
        self.saved_at = time.monotonic()
        with self.data_lock:
            rows = {**self.kept, **{n: {k: r[k] for k in STATE_KEYS} for n, r in self.rows.items()}}
        state = {"saved": datetime.now().isoformat(timespec="seconds"), "source": self.spec.source,
                 "audio": self.spec.audio, "rows": [rows[n] for n in sorted(rows)]}
        with self.state_lock:
            write_state(Path(self.folder), state)

    def add_log(self, message: str):
        with self.data_lock:
            self.log.append(message)
            if len(self.log) > MAX_LOG:
                drop = len(self.log) - MAX_LOG
                del self.log[:drop]
                self.log_start += drop

    def update_row(self, number: int, finished: bool = False, **values):
        with self.data_lock:
            row = self.rows.get(number)
            if row is None:
                return
            self.rev += 1
            row.update(values, rev=self.rev)
            if finished and row["total"]:
                row["done"] = row["total"]  # the last progress report can fall just short
        if "status" in values:
            self.save_state()

    def _run(self):
        try:
            job = engine.prepare_job(self.spec, self.scan)
            if self.only is not None:
                job.scan = dataclasses.replace(job.scan, rows=[r for r in job.rows if r.row_number in self.only])
                if not job.rows:
                    raise engine.JobError("Nothing left to download in this list.")
            with self.data_lock:
                self.rows = {r.row_number: {"row": r.row_number, "url": r.url, "name": r.name or "",
                                            "clip": engine.clip_text(r.clip), "folder": r.folder or "", "status": "queued",
                                            "done": 0, "total": 0, "speed": 0.0, "size": 0, "duration": 0.0,
                                            "detail": "", "path": "", "title": r.title, "license": "", "rev": 0}
                             for r in job.rows}
                self.ffmpeg = job.options.ffmpeg is not None
            if self.record and self.only is not None:
                self.kept = {r["row"]: r for r in read_state(Path(self.folder))["rows"]}
            self.save_state(force=True)
            if self.only is not None:
                self.add_log(f"Going on with {len(job.rows)} video{'s' if len(job.rows) != 1 else ''} of the list.")
            if self.browser:
                self.add_log(f"Sent from the browser: {len(job.rows)} video{'s' if len(job.rows) != 1 else ''}.")
            self.add_log(f"Saving to {self.folder}")
            if self.spec.audio:
                self.add_log(f"Saving only the audio, as .{self.spec.audio} files.")
            elif not self.ffmpeg:
                self.add_log("ffmpeg not found - quality is capped around 360p.")
            if self.spec.reuse_only:
                self.add_log("Only reuse-allowed videos (CC BY, CC BY-SA, CC0): each license is checked before downloading.")
            summary = engine.run_job(job, PageEvents(self), self.cancel)
            self.summary = {
                "counts": summary.counts,
                "elapsed": summary.elapsed,
                "bytes": summary.total_bytes,
                "duration": summary.total_duration,
                "folder_bytes": summary.folder_bytes,
                "folder_duration": summary.folder_duration,
                "report": summary.report_txt.exists(),
            }
        except engine.JobError as e:
            self.error = str(e)
        except Exception as e:  # noqa: BLE001 - never leave the page stuck on "running"
            self.error = f"{type(e).__name__}: {e}"
        finally:
            self.elapsed = time.monotonic() - self.started
            if self.rows:
                self.save_state(force=True)
            self.running = False
            start_grabbed()  # videos sent from the browser while this one ran

    def status(self, rev: int = -1, log_from: int = 0) -> dict:
        with self.data_lock:
            rows = [dict(r) for r in self.rows.values() if r["rev"] > rev]
            log = self.log[max(0, log_from - self.log_start):]
            log_end = self.log_start + len(self.log)
            total = len(self.rows)
            current_rev = self.rev
        return {
            "id": self.id,
            "browser": self.browser,
            "running": self.running,
            "stopping": self.running and self.cancel.is_set(),
            "folder": self.folder,
            "audio": self.spec.audio,  # "" for videos, else the audio format
            "ffmpeg": self.ffmpeg,
            "total": total,
            "rows": rows,
            "rev": current_rev,
            "log": log,
            "log_end": log_end,
            "elapsed": time.monotonic() - self.started if self.running else self.elapsed,
            "error": self.error,
            "summary": self.summary,
        }


job: DownloadJob | None = None
job_serial = 0
# Videos sent from the browser while a download runs, each with "video" or "audio":
# they start as soon as it ends.
grabbed: list[tuple[engine.VideoRow, str]] = []
# Videos from the browser's Download button, waiting for the app's question: video or audio only?
asks: list[dict] = []  # {"id", "url", "title"}
ask_serial = 0
asks_changed = threading.Condition()  # the page waits on it (/asks?since=), instead of polling
asks_version = 0
# Set by main.py: shows the app's window in front. False when there is none (a browser tab).
bring_to_front = None


def cancel_download():
    if job is not None and job.running:
        job.cancel.set()


def grab_folder(cfg: dict) -> Path | None:
    """Where videos sent from the browser go: the Downloader's output folder."""
    if cfg.get("download_output"):
        return Path(cfg["download_output"]).resolve()
    if cfg.get("download_file"):
        return default_output(cfg["download_file"])
    return None


def job_media(current: DownloadJob) -> str:
    return "audio" if current.spec.audio else "video"


def start_grabbed() -> None:
    """Download the videos sent from the browser, unless a download is running (it calls this when it ends).

    One download saves video or audio, so it takes the videos sent the same way as the
    first one waiting; the others go next.
    """
    global job
    with lock:
        if not grabbed or (job is not None and job.running):
            return
        media = grabbed[0][1]
        rows = [dataclasses.replace(row, row_number=i)
                for i, row in enumerate((row for row, m in grabbed if m == media), 1)]
        grabbed[:] = [(row, m) for row, m in grabbed if m != media]
        cfg = load_config()
        folder = grab_folder(cfg)
        try:
            options = clean_options(cfg.get("download_options") or {})
        except ValueError:
            options = clean_options({})
        options["media"] = media
        if folder is None:  # checked when they were sent; only a settings file edited since gets here
            grabbed.clear()
            return
        spec = make_spec({"source": "links", "links": "\n".join(row.url for row in rows)}, options, folder)
        job = DownloadJob(spec, engine.Scan([], "", None, rows, False), browser=True)


def from_extension() -> bool:
    """A request from the browser extension, on this PC.

    Browsers stamp every POST with the page's origin and no page can fake it, so a
    website can't start downloads: only the extension's own requests carry its origin.
    """
    origin = request.headers.get("Origin", "")
    return (request.remote_addr in ("127.0.0.1", "::1")
            and origin in (f"chrome-extension://{EXTENSION_ID}", f"extension://{EXTENSION_ID}"))


def error(msg: str, status: int = 400, **extra):
    return jsonify({"ok": False, "error": msg, **extra}), status


def local_only():
    if request.remote_addr not in ("127.0.0.1", "::1"):
        abort(400)


# ---------------------------------------------------------------- routes


@bp.get("/state")
def api_state():
    cfg = load_config()
    return jsonify({
        "file": cfg.get("download_file", ""),
        "output": cfg.get("download_output", ""),
        "source": {"source": "sheet", "links": [], "channel": "", "tabs": ["videos"], "queries": [], "per_query": 50,
                   **cfg.get("download_source", {})},
        "options": {**DEFAULTS, **cfg.get("download_options", {})},
        "ffmpeg": find_ffmpeg() is not None,
        "running": job is not None and job.running,
        "has_job": job is not None,
    })


@bp.post("/scan")
def api_scan():
    """List the videos: the sheet's sheets, columns and links, a channel's videos, or search results."""
    data = request.get_json(force=True)
    sheets: list[str] = []
    try:
        spec = make_spec(data, clean_options(data.get("options") or {}))
        if spec.source == "sheet":
            sheets = engine.sheet_names(spec.excel)
            if sheets and spec.sheet not in sheets:
                spec.sheet = sheets[0]
        scan = engine.scan_source(spec)
    except (engine.JobError, ValueError) as e:
        return error(str(e))
    except Exception as e:  # noqa: BLE001 - a corrupt workbook or an odd site is not a crash
        what = "the spreadsheet" if (data.get("source") or "sheet") == "sheet" else "the videos"
        return error(f"Couldn't read {what}: {e}")
    return jsonify({
        "source": spec.source,
        "sheets": sheets,
        "sheet": spec.sheet if sheets else "",
        "columns": scan.columns,
        "url_column": scan.url_column,
        "name_column": scan.name_column,
        "headerless": scan.headerless,
        "label": scan.label,
        "notes": scan.notes,
        "rows": [{"row": r.row_number, "url": r.url, "name": r.name or "", "title": r.title,
                  "clip": engine.clip_text(r.clip), "folder": r.folder or ""} for r in scan.rows],
        "clip_columns": scan.clip_columns,
        "folder_column": scan.folder_column or "",
        "default_output": str(default_output(str(spec.excel))) if spec.source == "sheet" else "",
    })


@bp.post("/start")
def api_start():
    global job
    data = request.get_json(force=True)
    if job is not None and job.running:
        return error("A download is already running.", 409)
    try:
        options = clean_options(data.get("options") or {})
        source = clean_source(data)
        file = (data.get("file") or "").strip().strip('"')
        output = (data.get("output") or "").strip().strip('"')
        if output:
            output_dir = Path(output).resolve()
        elif source["source"] == "sheet" and file:
            output_dir = default_output(file)
        elif source["source"] == "sheet":
            output_dir = None  # make_spec asks for the spreadsheet
        else:
            return error("Pick an output folder for the videos.")
        spec = make_spec(data, options, output_dir)
        # Resume / Retry: only these rows, from the exact list the page shows.
        only = {int(n) for n in data["only"]} if data.get("only") is not None else None
        listed = listed_scan(data) if spec.source in ("channel", "search") or only is not None else None
    except (engine.JobError, KeyError, TypeError, ValueError) as e:
        return error(str(e) or "Invalid settings.")
    if spec.source == "sheet" and not spec.excel.is_file():
        return error(f"Spreadsheet not found: {spec.excel}")
    remembered = {"download_file": str(spec.excel.resolve())} if spec.source == "sheet" else {}
    update_config(**remembered, download_output=output, download_options=options, download_source=source)
    with lock:
        job = DownloadJob(spec, listed, only)
    return jsonify({"ok": True})


@bp.post("/overview")
def api_overview():
    """The dataset in the output folder, across every run: videos, hours, size, licenses, channels."""
    data = request.get_json(force=True)
    output = (data.get("output") or "").strip().strip('"')
    file = (data.get("file") or "").strip().strip('"')
    if output:
        folder = Path(output)
    elif (data.get("source") or "sheet") == "sheet" and file:
        folder = default_output(file)
    elif job is not None:
        folder = Path(job.folder)
    else:
        return error("Pick an output folder to see what's in it.")
    try:
        return jsonify(engine.folder_overview(folder.resolve(), find_ffmpeg()))
    except engine.JobError as e:
        return error(str(e))


@bp.post("/last")
def api_last():
    """What's done of the list on screen, e.g. after the app restarted: each row's status from the
    last runs (recorded in the output folder) and whether its file is there now.

    Without "rows" (a channel or search isn't listed again by itself): the list the last run had,
    if it came from the same kind of source.
    """
    data = request.get_json(force=True)
    output = (data.get("output") or "").strip().strip('"')
    file = (data.get("file") or "").strip().strip('"')
    source = data.get("source") or "sheet"
    if output:
        folder = Path(output).resolve()
    elif source == "sheet" and file:
        folder = default_output(file)
    else:
        return jsonify({"saved": "", "rows": []})
    try:
        options = clean_options(data.get("options") or {})
    except (TypeError, ValueError):
        options = clean_options({})
    audio = options["audio_format"] if options["media"] == "audio" else ""
    state = read_state(folder)
    # By link and clip: two clips of one video are two rows with the same link.
    recorded = {(r.get("url"), r.get("clip") or ""): r for r in state["rows"]}
    if data.get("rows") is not None:
        listed = [{"row": int(r.get("row") or i), "url": str(r.get("url") or ""), "name": str(r.get("name") or ""),
                   "title": str(r.get("title") or ""), "clip": str(r.get("clip") or ""),
                   "folder": str(r.get("folder") or "")} for i, r in enumerate(data["rows"], 1)]
    elif state.get("source") in (source, ""):  # "": an old report, which doesn't say where its list came from
        listed = [{k: r.get(k) or "" for k in ("row", "url", "name", "title", "clip", "folder")} for r in state["rows"]]
    else:
        listed = []
    on_disk = engine.downloads_on_disk(folder, [
        engine.VideoRow(r["row"], r["url"], r["name"] or None, clip=engine.parse_clip(r["clip"]),
                        folder=engine.folder_name(r["folder"])) for r in listed], audio)
    rows = []
    undone = False  # a video the last runs saved that doesn't count now
    for item in listed:
        rec = recorded.get((item["url"], item["clip"])) or {}
        status = rec.get("status") or "queued"
        if status == "downloading":
            status = "cancelled"  # the app closed mid-download: Resume goes on with it
        path = on_disk.get(item["row"])
        if path:
            if status not in ("downloaded", "skipped"):
                status = "skipped"  # its file is there: Already there
        elif status in ("downloaded", "skipped"):
            status = "queued"  # its file is gone (moved, deleted, or saved as the other kind): to do again
            undone = True
        same_file = path is not None and rec.get("path") and Path(rec["path"]).name == path.name
        rows.append({
            **item, "title": item["title"] or rec.get("title") or "", "status": status,
            "path": str(path) if path else "", "size": engine.file_size(path) if path else 0,
            "duration": (rec.get("duration") or 0) if same_file else 0,
            "detail": (rec.get("detail") or "") if status in ("failed", "not_allowed") else "",
            "license": rec.get("license") or "",
        })
    # Saved as the other kind (video vs audio only), so some of its downloads don't count: say why.
    last_audio = state.get("audio")
    if last_audio is None:  # not recorded (a report, or an older record): tell by the files it saved
        saved = {Path(r["path"]).suffix.lower() for r in state["rows"] if r.get("status") == "downloaded" and r.get("path")}
        if saved & engine.VIDEO_EXTENSIONS:
            last_audio = ""
        elif saved & engine.AUDIO_EXTENSIONS:
            last_audio = saved.pop().lstrip(".")
    other_kind = undone and last_audio is not None and bool(last_audio) != bool(audio)
    return jsonify({"saved": state["saved"], "rows": rows,
                    "other_kind": ("audio" if last_audio else "video") if other_kind else ""})


@bp.get("/job")
def api_job():
    if job is None:
        return jsonify({"running": False, "rows": [], "log": []})
    return jsonify(job.status(int(request.args.get("rev", -1)), int(request.args.get("log", 0))))


@bp.post("/job/stop")
def api_job_stop():
    with lock:  # Stop means stop: videos the browser sent meanwhile don't start next
        dropped = len(grabbed)
        grabbed.clear()
    cancel_download()
    if dropped and job is not None:
        job.add_log(f"Also dropped {dropped} video{'s' if dropped != 1 else ''} sent from the browser.")
    return jsonify({"ok": True})


@bp.post("/settings")
def api_settings():
    """The page's output folder and settings as they change: what videos sent from the browser use."""
    data = request.get_json(force=True)
    try:
        options = clean_options(data.get("options") or {})
    except (TypeError, ValueError) as e:
        return error(str(e) or "Invalid settings.")
    update_config(download_output=(data.get("output") or "").strip().strip('"'), download_options=options)
    return jsonify({"ok": True})


@bp.get("/grab")
def api_grab_info():
    """For the extension's popup: where videos go, and how."""
    local_only()
    cfg = load_config()
    folder = grab_folder(cfg)
    options = {**DEFAULTS, **cfg.get("download_options", {})}
    return jsonify({
        "ok": True,
        "folder": str(folder) if folder else "",
        "media": options["media"],  # for an older extension, whose button has no Video / Audio choice
        "audio_format": options["audio_format"],
        "quality": options["quality"],
        "reuse_only": options["reuse_only"],
        "running": job is not None and job.running,
        "waiting": len(grabbed),
    })


def grab_settings() -> tuple[Path, dict]:
    """The folder and settings videos from the browser use. Raises JobError when they won't do."""
    cfg = load_config()
    folder = grab_folder(cfg)
    if folder is None:
        raise engine.JobError("Open the app's Downloader and pick an output folder first.")
    try:
        return folder, clean_options(cfg.get("download_options") or {})
    except ValueError as e:
        raise engine.JobError(f"Check the Downloader's settings: {e}") from e


def enqueue(url: str, title: str, media: str) -> str:
    """Download a video from the browser as "video" or "audio": started, queued or already there."""
    with lock:
        running = job is not None and job.running
        busy = {row.url for row, m in grabbed if m == media}
        if running and job.browser and job_media(job) == media:
            busy |= {row["url"] for row in job.rows.values() if row["status"] in ("queued", "downloading")}
        if url in busy:
            return "already"
        grabbed.append((engine.VideoRow(len(grabbed) + 1, url, None, title=title), media))
    start_grabbed()
    return "queued" if running else "started"


def changed_asks() -> None:
    global asks_version
    with asks_changed:
        asks_version += 1
        asks_changed.notify_all()


@bp.post("/grab")
def api_grab():
    """A video sent from the browser. With "media" "video" or "audio" it's downloaded now (with the
    Downloader's other settings), or as soon as the download running now ends. Without one (the
    Download button), the app comes to the front and asks which."""
    if not from_extension():
        abort(403)
    data = request.get_json(force=True)
    url = str(data.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return error("This video has no link the app can download.")
    try:
        folder, _ = grab_settings()
    except engine.JobError as e:
        return error(str(e), 409)
    title = " ".join(str(data.get("title") or "").split())[:200]
    media = data.get("media")
    if media in ("video", "audio"):
        status = enqueue(url, title, media)
        return jsonify({"ok": True, "status": status, "media": media, "folder": str(folder), "waiting": len(grabbed)})
    global ask_serial
    with lock:
        if not any(a["url"] == url for a in asks):
            ask_serial += 1
            asks.append({"id": ask_serial, "url": url, "title": title})
    changed_asks()
    shown = bool(bring_to_front and bring_to_front())
    # window False: the app runs in a browser tab, which the extension brings forward.
    return jsonify({"ok": True, "status": "ask", "window": shown, "folder": str(folder)})


@bp.get("/asks")
def api_asks():
    """Videos from the browser waiting for the question. With ?since=<version> the answer waits
    (up to 25 s) until that changes, so the page hears of a click at once without polling."""
    local_only()
    since = request.args.get("since", type=int)
    if since is not None:
        with asks_changed:
            asks_changed.wait_for(lambda: asks_version != since, timeout=25)
    with lock:
        waiting = [dict(a) for a in asks]
    cfg = load_config()
    folder = grab_folder(cfg)
    options = {**DEFAULTS, **cfg.get("download_options", {})}
    return jsonify({
        "version": asks_version,
        "asks": waiting,
        "folder": str(folder) if folder else "",
        "quality": options["quality"],
        "audio_format": options["audio_format"],
    })


@bp.post("/asks/<int:ask_id>")
def api_answer(ask_id):
    """The answer to the question: {"media": "video" | "audio"}, or none to skip the video."""
    local_only()
    data = request.get_json(force=True)
    with lock:
        ask = next((a for a in asks if a["id"] == ask_id), None)
        if ask is not None:
            asks.remove(ask)
    changed_asks()
    if ask is None:
        return error("That video was already answered.", 404)
    media = data.get("media")
    if media not in ("video", "audio"):
        return jsonify({"ok": True, "status": "skipped"})
    try:
        grab_settings()
    except engine.JobError as e:
        return error(str(e), 409)
    return jsonify({"ok": True, "status": enqueue(ask["url"], ask["title"], media), "media": media})


@bp.get("/extension")
def api_extension():
    """Where the browser extension is, for its setup steps."""
    return jsonify({"path": str(EXTENSION_DIR), "exists": EXTENSION_DIR.is_dir()})


@bp.post("/extension/reveal")
def api_extension_reveal():
    local_only()
    if not EXTENSION_DIR.is_dir():
        return error(f"The extension folder is missing: {EXTENSION_DIR}")
    os.startfile(EXTENSION_DIR)
    return jsonify({"ok": True})


@bp.post("/reveal")
def api_reveal():
    """Open the output folder, the report or a downloaded video (only on the PC the app runs on)."""
    local_only()
    data = request.get_json(force=True)
    if job is not None:
        target = Path(job.folder)
    else:  # nothing downloaded yet this session: the folder from the last settings
        cfg = load_config()
        if cfg.get("download_output"):
            target = Path(cfg["download_output"])
        elif cfg.get("download_file"):
            target = default_output(cfg["download_file"])
        else:
            return error("Pick a spreadsheet and an output folder first.")
        if data.get("what") != "folder":
            abort(400)
    if data.get("what") == "report":
        target = target / engine.REPORT_TXT
    elif data.get("what") == "video":
        row = job.rows.get(int(data.get("row", -1)))
        if not row or not row["path"]:
            abort(400)
        target = Path(row["path"])
    if not target.exists():
        return error(f"{target} doesn't exist yet.")
    os.startfile(target)
    return jsonify({"ok": True})
