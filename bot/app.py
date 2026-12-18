"""
Bot service HTTP app -- implements the TUTOR_BOT.md contract the Phase 1 backend
drives:

    POST   /bots                      -> {runtime_id}
    DELETE /bots/{runtime_id}
    POST   /bots/{runtime_id}/messages

It also serves the Zoom Web SDK client page (static/) with the cross-origin
isolation headers the SDK needs, and verifies the shared secret on inbound
control calls when configured.

`build_app(...)` takes injectable factories so the orchestration is testable
with fakes; `app = build_app()` is the module-level instance uvicorn runs.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .capture import CaptureLoop
from .cpu_meter import report as cpu_report
from .config import Config, load_config
from .manager import BotManager
from .meeting_client import build_meeting_client
from .storage import build_storage
from .backend_client import BackendClient

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

BUILD = "capture-69"

# What the CIA sweep poke last did, shown on /healthz. This box is the one
# machine always awake, so its health page is where a person reads whether
# exam recordings are being delivered, with no secret and no log to open.
CIA_STATE: Dict[str, Any] = {"pinger": "not started"}

# The uploader API, where the CIA sweep lives. NOT the backend this bot
# reports attendance to: BACKEND_URL is the attendance console (learn), and
# the first two builds of the poke knocked there, where every poke was
# answered 401 "Please log in" while the exams sat on Zoom.
DEFAULT_UPLOADER_URL = "https://zoomrecordings-attendance.onrender.com"


def _gallery_summary(manager, runtime_id: str) -> Optional[Dict[str, Any]]:
    """The gallery walk of one live session, in counts: turns made and
    refused, and how the last trip round the gallery went. Public on /memz
    beside the memory figures, because whether every face gets its turn is
    a question anyone should be able to answer from outside."""
    try:
        loop = manager._require(runtime_id).loop
    except Exception:
        return None
    if loop is None or getattr(loop, "lookout", False):
        return None
    try:
        rep = loop.gallery_report()
    except Exception:
        return None
    trip = rep.get("last_trip") or {}
    return {"paged": rep.get("paged"), "turns": rep.get("turns"),
            "failures": rep.get("failures"),
            "last_trip_seconds": trip.get("seconds"),
            "last_trip_pages": trip.get("pages"),
            "last_trip_cameras_seen": trip.get("seen"),
            "last_trip_cameras_on": trip.get("cameras")}


class MessageIn(BaseModel):
    channel: str = "public"
    text: str
    to_participant_id: Optional[str] = None


class CaptureConfigIn(BaseModel):
    interval_seconds: Optional[int] = None
    store_images: Optional[bool] = None
    room_snapshot_seconds: Optional[int] = None
    student_photo_seconds: Optional[int] = None


def build_app(
    config: Optional[Config] = None,
    *,
    backend=None,
    client_factory: Optional[Callable] = None,
    storage_factory: Optional[Callable] = None,
) -> FastAPI:
    config = config or load_config()
    backend = backend or BackendClient(config.backend_url, config.bot_shared_secret)
    manager = BotManager(
        config, backend,
        client_factory=client_factory or build_meeting_client,
        storage_factory=storage_factory or build_storage,
    )

    app = FastAPI(title="Live Tutor Bot", version="1.0.0")
    app.state.config = config
    app.state.manager = manager

    def _check_secret(provided: Optional[str]) -> None:
        if config.bot_shared_secret and provided != config.bot_shared_secret:
            raise HTTPException(status_code=401, detail="Invalid bot secret")

    @app.middleware("http")
    async def _cross_origin_isolation(request: Request, call_next):
        """The Zoom Web SDK needs SharedArrayBuffer -> cross-origin isolation."""
        resp = await call_next(request)
        if request.url.path.startswith(("/static", "/lib")):
            resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
            resp.headers["Cross-Origin-Embedder-Policy"] = "require-corp"
        return resp

    static_dir = Path(__file__).parent / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # The SDK fetches its audio/video wasm and workers once a meeting
    # starts. Depending on version it resolves them relative to its own
    # script or from /lib at the root, so serve both. Cheap insurance
    # against the join getting further and then dying on a 404 for a
    # worker file, which reads as a totally different bug.
    vendor_lib = static_dir / "vendor" / "lib"
    if vendor_lib.exists():
        app.mount("/lib", StaticFiles(directory=str(vendor_lib)), name="zoomsdk-lib")

    @app.on_event("startup")
    async def _snapshot_janitor():
        """Delete room and face pictures older than the retention window.

        Off by default (owner's decision, 2026-09-04: the pictures are kept
        for good). Set BOT_IMAGE_RETENTION_DAYS to a positive number of days
        to turn automatic deletion back on. Even then it refuses to run
        without a configured parent folder: the janitor must never roam
        beyond the fence of our own snapshot folder.
        """
        days = int(os.getenv("BOT_IMAGE_RETENTION_DAYS", "0") or 0)
        if days <= 0 or not config.drive_folder_id:
            return

        async def run():
            from .storage import purge_drive_older_than
            while True:
                try:
                    n = await asyncio.to_thread(
                        purge_drive_older_than, config.drive_folder_id, days)
                    if n:
                        logger.info("[JANITOR] deleted %d expired snapshot files and folders", n)
                except Exception as e:
                    logger.warning("[JANITOR] retention purge failed: %s", e)
                await asyncio.sleep(24 * 3600)

        asyncio.create_task(run())

    @app.on_event("startup")
    async def _cia_sweep_pinger():
        """Poke the uploader's CIA sweep on a timer.

        The uploader API naps on the free tier, so its own scheduler cannot
        be trusted to run; this box is always awake. The poke both wakes
        the API and triggers one sweep (exam recordings titled CIA get
        delivered to the grading wizard's Drive folder). One tiny HTTP
        POST every BOT_CIA_SWEEP_PING_MINUTES (default 45; 0 turns it
        off) to BOT_CIA_SWEEP_URL (default: the uploader's public
        address), with the shared secret when this box holds one and
        without it otherwise: the uploader accepts the poke as it is when
        no secret is configured there, the same rule as its other bot
        endpoints. Two faults kept this from working through 2026-09-08:
        the poke was aimed at BACKEND_URL, which is the attendance console
        and answered 401, and the uploader refused a poke without a
        secret. Failures are logged, kept on /healthz, and waited out;
        nothing here can touch a meeting.
        """
        minutes = int(os.getenv("BOT_CIA_SWEEP_PING_MINUTES", "45") or 0)
        if minutes <= 0:
            CIA_STATE["pinger"] = "off (BOT_CIA_SWEEP_PING_MINUTES is 0)"
            return
        base = (os.getenv("BOT_CIA_SWEEP_URL") or DEFAULT_UPLOADER_URL).rstrip("/")
        CIA_STATE.update({"pinger": f"every {minutes} minutes", "target": base,
                          "with_secret": bool(config.bot_shared_secret)})

        async def run():
            import httpx
            headers = ({"X-Tutor-Bot-Secret": config.bot_shared_secret}
                       if config.bot_shared_secret else {})
            await asyncio.sleep(300)  # let boot settle before the first poke
            while True:
                stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
                try:
                    # Generous timeout: the poke may be what wakes a napping
                    # free-tier service, and cold starts take up to a minute.
                    async with httpx.AsyncClient(timeout=90.0) as client:
                        r = await client.post(f"{base}/api/cia/sweep", headers=headers)
                    CIA_STATE.update({"last_poke_at": stamp,
                                      "last_poke": {"status": r.status_code, "body": r.text[:200]}})
                    logger.info("[CIA-PING] Swept: %s %s", r.status_code, r.text[:120])
                except Exception as e:
                    CIA_STATE.update({"last_poke_at": stamp, "last_poke": {"error": str(e)[:200]}})
                    logger.warning("[CIA-PING] Poke failed (retrying next tick): %s", e)
                # A sweep can spend minutes on one recording; the status is
                # read once it has had time to finish, so the health page
                # shows what the sweep did rather than "running".
                await asyncio.sleep(180)
                try:
                    async with httpx.AsyncClient(timeout=90.0) as client:
                        s = await client.get(f"{base}/api/cia/status", headers=headers)
                    CIA_STATE["last_status"] = (s.json() if s.status_code == 200
                                                else {"status": s.status_code, "body": s.text[:200]})
                except Exception as e:
                    CIA_STATE["last_status"] = {"error": str(e)[:200]}
                await asyncio.sleep(max(60, minutes * 60 - 180))

        asyncio.create_task(run())

    @app.on_event("shutdown")
    async def _shutdown():
        await manager.shutdown()
        closer = getattr(backend, "aclose", None)
        if closer is not None:
            await closer()

    @app.get("/healthz")
    async def healthz():
        # BUILD lets the console prove which code a deploy is actually
        # running, instead of inferring it from behaviour. memory is the
        # container's own meter, live, so nobody has to guess how close to
        # the kill line a class is running: 0.85 throttles, at 1.0 the
        # platform kills the container.
        # memory is the working set (held memory minus the file cache the
        # kernel reclaims first); memory_with_cache is the raw cgroup
        # number, shown so the two can be compared on a live machine.
        # drive says whether saved pictures (the whole-class grid and the
        # per-student photos) can actually land: both a destination folder
        # and service-account credentials have to be set on this machine.
        # Without it the pictures are taken and thrown away, so the console
        # can stop guessing why a Drive folder stays empty.
        # cia is the exam-delivery poke: whether it runs, what the API
        # answered last, and the last sweep's summary (CIA_STATE).
        drive_creds = bool(os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE")
                           or os.getenv("GOOGLE_CLIENT_EMAIL"))
        # driver says how the browser is driven: cdp is Chromium over its
        # own DevTools pipe with no helper program; playwright is the
        # older relay, kept behind BOT_BROWSER_DRIVER as the way back.
        from .meeting_client import browser_driver_name
        return {"ok": True, "sdk_configured": bool(config.sdk_key), "build": BUILD,
                "driver": browser_driver_name(),
                "memory": round(CaptureLoop.memory_fraction(), 3),
                # What this box is allowed, so a plan change is visible
                # here rather than inferred from a percentage.
                "memory_limit_mb": CaptureLoop.memory_limit_mb(),
                "memory_with_cache": round(CaptureLoop.memory_fraction(with_cache=True), 3),
                # The processor: how busy, and how often the platform held
                # the container back, since the last time this was asked.
                "cpu": cpu_report(),
                "drive": {"folder": bool(config.drive_folder_id), "credentials": drive_creds,
                          "ready": bool(config.drive_folder_id) and drive_creds},
                "cia": dict(CIA_STATE)}

    @app.get("/memz")
    async def memz():
        """Where the memory goes, per process. The budgeting view: it names
        the real consumer (the browser, its renderer, the Python service)
        so a memory fix is aimed, not guessed. Public like /healthz: it
        carries process names and sizes, never user data, and being able to
        read it from anywhere is the point."""
        try:
            data = CaptureLoop.memory_breakdown()
        except Exception as e:
            data = {"error": str(e)}
        data["fraction_working_set"] = round(CaptureLoop.memory_fraction(), 3)
        data["fraction_with_cache"] = round(CaptureLoop.memory_fraction(with_cache=True), 3)
        # Shared memory the browser keeps decoded frames in.
        try:
            st = os.statvfs("/dev/shm")
            data["shm_used_mb"] = round((st.f_blocks - st.f_bfree) * st.f_frsize / 1048576, 1)
        except OSError:
            data["shm_used_mb"] = None
        # Per live session: is Zoom's camera signal still arriving? With the
        # lookout's video rendering cut to one tile, a rising count is the
        # proof the cut cost nothing the record depends on.
        sessions = []
        for info in manager.list_sessions():
            rid = info.get("runtime_id") if isinstance(info, dict) else None
            if not rid:
                continue
            try:
                diag = await manager._require(rid).client.diagnostics()
                sessions.append({
                    "runtime_id": rid,
                    "lookout": diag.get("lookout"),
                    "participants": len(diag.get("raw") or []),
                    "camera_signal_total": diag.get("cameraSignalTotal"),
                    "last_camera_signal_at": diag.get("lastCameraSignalAt"),
                    "page_build": diag.get("pageBuild"),
                    # Where the page's own memory sits (the browser's
                    # per-page measurement), so growth can be placed.
                    "page_memory": diag.get("pageMemory"),
                    "media_elements": diag.get("mediaElements"),
                    # Whether the gallery is turning, so every face on it
                    # gets its turn: counts only, never names.
                    "gallery": _gallery_summary(manager, rid),
                })
            except Exception as e:
                sessions.append({"runtime_id": rid, "error": str(e)[:120]})
        data["sessions"] = sessions
        return data

    @app.get("/bots")
    async def list_bots(x_tutor_bot_secret: Optional[str] = Header(default=None)):
        """Which bots are actually live in this process.

        The authoritative answer to "is the bot still in that meeting". A
        control plane that only reads its own records cannot tell a live bot
        from one whose container was redeployed underneath it.
        """
        _check_secret(x_tutor_bot_secret)
        return {"bots": manager.list_sessions()}

    @app.post("/bots")
    async def join_meeting(request: Request, x_tutor_bot_secret: Optional[str] = Header(default=None)):
        _check_secret(x_tutor_bot_secret)
        payload = await request.json()
        try:
            runtime_id = await manager.join(payload)
        except (ValueError, RuntimeError) as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            logger.exception("join failed")
            raise HTTPException(status_code=500, detail=f"join failed: {e}")
        return {"runtime_id": runtime_id}

    @app.delete("/bots/{runtime_id}")
    async def leave_meeting(runtime_id: str, x_tutor_bot_secret: Optional[str] = Header(default=None)):
        _check_secret(x_tutor_bot_secret)
        await manager.leave(runtime_id)
        return JSONResponse({"ok": True})

    @app.get("/bots/{runtime_id}/screenshot")
    async def bot_screenshot(runtime_id: str,
                             x_tutor_bot_secret: Optional[str] = Header(default=None)):
        """PNG of the bot's whole browser page.

        The evidence view: when capture or camera state is disputed, this is
        what the bot is actually looking at, not a description of it.
        """
        _check_secret(x_tutor_bot_secret)
        try:
            session = manager._require(runtime_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown runtime_id")
        shot = await session.client.page_screenshot()
        if shot is None:
            raise HTTPException(status_code=503, detail="no page to screenshot")
        return Response(content=shot, media_type="image/png")

    @app.get("/bots/{runtime_id}/face-check/{user_id}")
    async def face_check(runtime_id: str, user_id: str,
                         x_tutor_bot_secret: Optional[str] = Header(default=None)):
        """One frame, checked for a face, with a box drawn around every hit.

        The calibration view: the exact production detector on the exact
        production capture, made visible, so "what counted as a face" is
        something an operator can look at instead of guess about.
        """
        _check_secret(x_tutor_bot_secret)
        try:
            session = manager._require(runtime_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown runtime_id")
        frame = await session.client.capture_user(user_id)
        if frame is None:
            raise HTTPException(
                status_code=404,
                detail="No video tile is rendered for this person right now.")
        from .face import face_check_annotated
        found, png = await asyncio.to_thread(face_check_annotated, frame)
        if png is None:
            raise HTTPException(status_code=500, detail="could not analyse the frame")
        return Response(content=png, media_type="image/png",
                        headers={"X-Face-Found": "true" if found else "false"})

    @app.get("/bots/{runtime_id}/diagnostics")
    async def bot_diagnostics(runtime_id: str,
                              x_tutor_bot_secret: Optional[str] = Header(default=None)):
        """What the Zoom SDK itself reports, unmapped.

        Camera state is the field the whole participation rule rests on. When
        it disagrees with what someone sees in their own Zoom window, this is
        the only way to tell a bad mapping from a bad SDK reading.
        """
        _check_secret(x_tutor_bot_secret)
        try:
            session = manager._require(runtime_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown runtime_id")
        data = await session.client.diagnostics()
        # How the gallery walk is going: every face can only be checked
        # when its page is on screen, so this is the coverage, in numbers.
        if session.loop is not None:
            try:
                data["galleryWalk"] = session.loop.gallery_report()
            except Exception:
                pass
        # The container's own memory meter rides along. Face checking is
        # governed by it, so the console can say "faces are waiting because
        # memory is at 91 percent" instead of showing a silent zero.
        try:
            data["memory"] = round(CaptureLoop.memory_fraction(), 3)
        except Exception:
            pass
        return data

    @app.post("/bots/{runtime_id}/breakout-test")
    async def bot_breakout_test(runtime_id: str, body: Optional[Dict[str, Any]] = None,
                                x_tutor_bot_secret: Optional[str] = Header(default=None)):
        """Whether this seat can run breakout rooms: its role, then make,
        open and close test rooms. For an empty test meeting only."""
        _check_secret(x_tutor_bot_secret)
        try:
            session = manager._require(runtime_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown runtime_id")
        body = body or {}
        names = body.get("names") if isinstance(body.get("names"), list) else None
        return await session.client.breakout_test(
            names=names, open_seconds=int(body.get("open_seconds") or 15),
            make_cohost=(str(body["make_cohost"])[:80] if body.get("make_cohost") else None))

    @app.post("/bots/{runtime_id}/rooms")
    async def bot_rooms(runtime_id: str, body: Optional[Dict[str, Any]] = None,
                        x_tutor_bot_secret: Optional[str] = Header(default=None)):
        """The class's breakout rooms made to match the academy's (owner,
        2026-12-17: "The point is the rooms on Zoom must always match the
        rooms on the website"). action is look, set or close; set takes the
        rooms by name, each with its people, and open, autoJoin, selfSelect
        and waitSeconds. Setting and closing need a host or co-host seat."""
        _check_secret(x_tutor_bot_secret)
        try:
            session = manager._require(runtime_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown runtime_id")
        body = body or {}
        action = str(body.get("action") or "look")
        if action not in ("look", "set", "close"):
            raise HTTPException(status_code=400, detail="action is look, set or close")
        rooms = []
        for r in (body.get("rooms") if isinstance(body.get("rooms"), list) else [])[:50]:
            if not isinstance(r, dict):
                continue
            people = []
            for p in (r.get("people") if isinstance(r.get("people"), list) else [])[:40]:
                if not isinstance(p, dict):
                    continue
                people.append({
                    "key": str(p.get("key") or "")[:40],
                    "name": str(p.get("name") or "")[:120],
                    "number": str(p.get("number") or "")[:20],
                    "userIds": [str(x)[:20] for x in (p.get("userIds") or [])
                                if isinstance(x, (str, int))][:6],
                })
            rooms.append({"name": str(r.get("name") or "")[:60], "people": people})
        clean: Dict[str, Any] = {"action": action, "rooms": rooms,
                                 "open": bool(body.get("open")),
                                 "autoJoin": bool(body.get("autoJoin")),
                                 "selfSelect": body.get("selfSelect") is not False,
                                 "backToMain": body.get("backToMain") is not False,
                                 "admit": bool(body.get("admit"))}
        if body.get("waitSeconds") is not None:
            try:
                clean["waitSeconds"] = max(0, min(120, int(body["waitSeconds"])))
            except (TypeError, ValueError):
                pass
        return await session.client.rooms(clean)

    @app.post("/bots/{runtime_id}/capture")
    async def capture_now(runtime_id: str,
                          x_tutor_bot_secret: Optional[str] = Header(default=None)):
        """Run one attendance sweep right now, without waiting for the interval."""
        _check_secret(x_tutor_bot_secret)
        try:
            recorded = await manager.capture_now(runtime_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown runtime_id")
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"capture failed: {e}")
        return {"ok": True, "recorded": recorded}

    @app.patch("/bots/{runtime_id}/capture")
    async def update_capture(runtime_id: str, body: CaptureConfigIn,
                             x_tutor_bot_secret: Optional[str] = Header(default=None)):
        """Retune a running attendance loop without a dismiss and re-summon."""
        _check_secret(x_tutor_bot_secret)
        try:
            cfg = manager.set_capture_config(
                runtime_id,
                interval_seconds=body.interval_seconds,
                store_images=body.store_images,
                room_snapshot_seconds=body.room_snapshot_seconds,
                student_photo_seconds=body.student_photo_seconds,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown runtime_id")
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"reconfigure failed: {e}")
        return {"ok": True, **cfg}

    @app.post("/bots/{runtime_id}/messages")
    async def send_message(runtime_id: str, body: MessageIn,
                           x_tutor_bot_secret: Optional[str] = Header(default=None)):
        _check_secret(x_tutor_bot_secret)
        try:
            delivered = await manager.send(runtime_id, body.channel, body.text,
                                           body.to_participant_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown runtime_id")
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"send failed: {e}")
        # delivered means Zoom echoed the message back, the only proof it was
        # actually distributed. ok alone only ever meant "the SDK took it".
        return JSONResponse({"ok": True, "delivered": bool(delivered)})

    return app


app = build_app()
