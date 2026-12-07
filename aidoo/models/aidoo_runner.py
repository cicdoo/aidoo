# -*- coding: utf-8 -*-
# Copyright 2026 CICDoo (https://cicdoo.com)
# SPDX-License-Identifier: LGPL-3.0-or-later OR LicenseRef-Aidoo-Commercial
# Dual-licensed: open source (LGPL-3, see LICENSE) or commercial (see COMMERCIAL_LICENSE.md).
"""Generic, provider-agnostic CLI runner.

Owns the orchestration that is identical for every AI CLI — the background
worker thread, the stdout pump + deadline loop, persisting the streamed message
to the DB, and broadcasting over the Odoo bus. Everything provider-specific is
delegated to the session's adapter (``aidoo.provider.<code>``):

* ``adapter._prepare_run(ctx)``     -> argv / env / cwd / stdin / cleanup
* ``adapter._normalize_event(evt)`` -> a stream of common ops this runner applies
* ``adapter._post_run(...)``        -> optional fallback text
"""
import json
import logging
import os
import queue
import socket
import subprocess
import sys
import threading
import time

try:
    import resource
except ImportError:  # non-Unix (dev only; production is Linux)
    resource = None

from odoo import _, api, models
from odoo.exceptions import UserError
from odoo.modules.registry import Registry

from .aidoo_session import TITLE_CLOSE, TITLE_OPEN

_logger = logging.getLogger(__name__)

# A reply that opens a title tag but never closes it within this many
# characters is not a title: the held text is released unchanged.
_TITLE_MAX_CHARS = 300

# Max delay before streamed text deltas are written/emitted to the chat.
_STREAM_FLUSH_S = 0.15
# How often a running turn checks whether it was stopped from another node.
_STOP_CHECK_S = 5


def _lift_rlimit_as():
    """Raise the child's RLIMIT_AS soft limit back to the hard limit.

    Odoo workers cap their address space at ``limit_memory_hard`` (soft only;
    the hard limit stays unlimited). Bun-based CLIs (Claude) reserve large JIT
    address ranges far beyond their RSS and die mid-run with a SIGILL panic
    under the inherited cap. Runs as ``preexec_fn`` between fork and exec, so
    it must stay minimal: no imports, no logging.
    """
    try:
        _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        resource.setrlimit(resource.RLIMIT_AS, (hard, hard))
    except (ValueError, OSError):
        pass


class AiAssistantRunner(models.AbstractModel):
    _name = "aidoo.runner"
    _description = "Aidoo AI Assistant CLI Runner"

    def _adapter(self, session):
        """The provider adapter for this session."""
        return self.env["aidoo.provider.%s" % session.provider]

    # ------------------------------------------------------------------
    # Launch (runs in the request env, as the user)
    # ------------------------------------------------------------------
    def _launch(self, session, prompt, is_first, token, pending_audio=None):
        adapter = self._adapter(session)
        # Native (in-process) providers spawn no subprocess: skip CLI path
        # resolution, the loopback bridge token/routing sid, and the CLI auth env.
        native = adapter._is_native
        cli_path = "" if native else adapter._resolve_cli_path()
        scratch = session._get_scratch_dir()
        # A persona-driven session runs on the persona's model when one is set
        # (falling back to the provider's configured default).
        model = session.persona_id.sudo().model or adapter._model()
        max_turns = int(session._config("max_turns", 30))
        timeout_s = int(session._config("timeout_s", 900))
        base_url = session._config("base_url", "http://127.0.0.1:8069")
        python_bin = session._config("python_bin", "") or sys.executable
        target_db = session._target_db()
        routing_sid = "" if native else session._mint_routing_sid(target_db)
        bridge_script = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), "bridge", "mcp_server.py")
        # Credentials load under the credential user (the persona's dedicated
        # service account when persona-driven, else the invoking user). Tools
        # still run as session.user_id — see ctx["uid"] below.
        cred_user = session._credential_user()
        try:
            oauth_env = {} if native else adapter._oauth_env(cred_user)
        except UserError:
            # A login found dead while renewing it is dropped (see the Claude
            # adapter); a shared account may now apply. Re-resolve once.
            fallback = session._credential_user()
            if fallback == cred_user:
                raise
            cred_user = fallback
            oauth_env = adapter._oauth_env(cred_user)
        own = session.persona_id.bot_user_id or session.user_id
        if cred_user != own:
            _logger.info("AI assistant: session %s (user %s) runs on shared %s "
                         "account (service user %s)", session.id,
                         session.user_id.id, session.provider, cred_user.id)
        # Align the CLI's stored account identity with the credential user (Claude).
        if not native:
            adapter._sync_cli_account(cred_user)
        # On a multi-node cluster the previous turn may have run on another node:
        # bring this node's copy of the conversation's CLI state and uploads up
        # to date before the CLI looks for them. Best effort — Claude replays
        # history when its transcript is still missing.
        try:
            if not native:
                session._restore_cli_state(adapter, cred_user)
            session._restore_uploads()
        except Exception:  # noqa: BLE001
            _logger.warning("AI assistant: restoring node-local state for session %s "
                            "failed", session.id, exc_info=True)
        allowed_tools = sorted(session._effective_tools())
        excluded_models = sorted(session.user_id.sudo()._ai_excluded_models())
        identity = session._run_identity(set(allowed_tools))

        # ``is_first`` is turn-based (passed by send_message). Each adapter decides
        # internally how to honor resume vs. start fresh (Claude checks its
        # transcript on disk; Codex resumes by thread id; Gemini/Grok replay
        # history into the prompt).
        ctx = {
            "provider": session.provider,
            "dbname": self.env.cr.dbname,
            "uid": session.user_id.id,
            "session_id": session.id,
            "cli_session_id": session.cli_session_id,
            "prompt": prompt,
            "is_first": is_first,
            "cli_path": cli_path,
            "scratch": scratch,
            "uploads_dir": session._uploads_dir(create=True),
            "model": model,
            "max_turns": max_turns,
            "timeout_s": timeout_s,
            "base_url": base_url,
            "python_bin": python_bin,
            "target_db": target_db,
            "routing_sid": routing_sid,
            "bridge_script": bridge_script,
            "token": token,
            "oauth_env": oauth_env,
            "allowed_tools": allowed_tools,
            "excluded_models": excluded_models,
            "identity": identity,
            "output_format": adapter._pconfig("output_format", ""),
            # Audio uploads transcribed in the worker thread, before dispatch,
            # so the transcript files exist when the CLI Reads them.
            "pending_audio": pending_audio or [],
        }
        thread = threading.Thread(
            target=self._run_worker, args=(ctx,), daemon=True,
            name="aidoo_run_%s" % session.id)
        self.env.cr.postcommit.add(thread.start)

    # ------------------------------------------------------------------
    # Background worker (own cursor)
    # ------------------------------------------------------------------
    def _run_worker(self, ctx):
        registry = Registry(ctx["dbname"])
        with registry.cursor() as cr:
            env = api.Environment(cr, ctx["uid"], {})
            session = env["aidoo.session"].browse(ctx["session_id"])
            runner = env["aidoo.runner"]
            try:
                if ctx.get("pending_audio"):
                    session._transcribe_pending(ctx["pending_audio"])
                    cr.commit()
                if runner._adapter(session)._is_native:
                    runner._execute_native(env, session, ctx)
                else:
                    runner._execute(env, session, ctx)
            except Exception as e:
                _logger.exception("AI assistant run failed")
                runner._finalize_pending_tools(env, session, "error")
                session.write({"state": "error", "last_error": str(e)})
                runner._emit(session, {"kind": "error", "error": str(e)})
                cr.commit()
                try:
                    session._deliver_result(False)
                except Exception:  # noqa: BLE001
                    _logger.exception("AI assistant: result delivery failed")

    def _execute(self, env, session, ctx):
        adapter = self._adapter(session)
        prep = adapter._prepare_run(ctx)
        argv, run_env = prep["argv"], prep["env"]
        cwd, stdin_data, cleanup = prep["cwd"], prep.get("stdin"), prep.get("cleanup") or []

        _logger.info("AI assistant: spawning %s provider=%s (session %s)",
                     ctx["cli_path"], ctx["provider"], ctx["session_id"])
        proc = subprocess.Popen(
            argv, cwd=cwd, env=run_env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=(subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL),
            text=True, bufsize=1,
            preexec_fn=(_lift_rlimit_as if resource else None))
        if stdin_data is not None:
            try:
                proc.stdin.write(stdin_data)
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                _logger.debug(
                    "AI assistant: writing stdin to %s failed (process already "
                    "gone?)", ctx["provider"], exc_info=True)

        session.write({"last_run_pid": proc.pid, "last_run_host": socket.gethostname()})
        self._emit(session, {"kind": "started"})
        env.cr.commit()
        # A Stop (or the reaper) handled by another node cannot signal our
        # child; it flips the session out of 'running' and we kill it here.
        next_stop_check = time.time() + _STOP_CHECK_S

        deadline = time.time() + ctx["timeout_s"]
        # Keep the Discuss "typing…" indicator alive across long runs (clients
        # clear it after 60s without a refresh).
        next_typing = time.time() + 40
        msg_map = {}          # cli message id -> aidoo.message record id
        state = {}            # adapter scratchpad for stream parsing
        produced_text = {"any": False}
        line_q = queue.Queue()
        # Streamed text deltas are coalesced so we don't commit + bus-send per
        # token: pending holds consecutive appends for one CLI message id.
        pending = {"msg_id": None, "text": "", "since": 0.0}
        tstate = self._title_state(ctx)

        def _flush_pending():
            if not pending["text"]:
                return False
            op = {"op": "text", "msg_id": pending["msg_id"], "text": pending["text"]}
            pending["text"] = ""
            self._apply_op(env, session, op, msg_map, produced_text)
            return True

        def _pump(pipe, q):
            try:
                for ln in pipe:
                    q.put(ln)
            finally:
                q.put(None)

        # Drain stderr concurrently into a buffer. Reading it only after the
        # process exits can deadlock: a CLI that writes more than the pipe buffer
        # (~64KB) to stderr blocks on that write, stops producing stdout, and the
        # run hangs. A dedicated pump keeps the pipe empty so the CLI never blocks.
        stderr_buf = []

        def _drain_stderr(pipe, buf):
            try:
                for ln in pipe:
                    buf.append(ln)
            except (ValueError, OSError):
                pass

        reader = threading.Thread(
            target=_pump, args=(proc.stdout, line_q), daemon=True,
            name="aidoo_read_%s" % ctx["session_id"])
        reader.start()
        stderr_reader = None
        if proc.stderr:
            stderr_reader = threading.Thread(
                target=_drain_stderr, args=(proc.stderr, stderr_buf), daemon=True,
                name="aidoo_err_%s" % ctx["session_id"])
            stderr_reader.start()
        try:
            while True:
                if session.discuss_channel_id and time.time() > next_typing:
                    session._discuss_set_typing(True)
                    next_typing = time.time() + 40
                    env.cr.commit()
                remaining = deadline - time.time()
                if remaining <= 0:
                    proc.kill()
                    raise TimeoutError("Run exceeded timeout")
                if time.time() > next_stop_check:
                    next_stop_check = time.time() + _STOP_CHECK_S
                    _flush_pending()
                    env.cr.commit()  # a fresh snapshot sees the other node's write
                    session.invalidate_recordset(["state"])
                    if session.state != "running" and proc.poll() is None:
                        _logger.info("AI assistant: session %s stopped elsewhere, "
                                     "killing its CLI", ctx["session_id"])
                        proc.terminate()
                wait = min(remaining, 5)
                if pending["text"]:
                    wait = min(wait, max(0.0, pending["since"] + _STREAM_FLUSH_S - time.time()))
                try:
                    line = line_q.get(timeout=max(0.01, wait))
                except queue.Empty:
                    if _flush_pending():
                        env.cr.commit()
                    if proc.poll() is not None:
                        break
                    continue
                if line is None:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                except ValueError:
                    _logger.debug("AI assistant: dropping non-JSON line: %.200s",
                                  line)
                    continue
                dirty = False
                for raw_op in adapter._normalize_event(evt, state):
                    for op in self._title_filter(session, tstate, raw_op):
                        if self._feed_text_op(op, pending):
                            continue
                        _flush_pending()
                        self._apply_op(env, session, op, msg_map, produced_text)
                        dirty = True
                if pending["text"] and time.time() - pending["since"] >= _STREAM_FLUSH_S:
                    dirty = _flush_pending() or dirty
                if dirty:
                    env.cr.commit()
            for op in self._title_release(tstate, done=True):
                if not self._feed_text_op(op, pending):
                    _flush_pending()
                    self._apply_op(env, session, op, msg_map, produced_text)
            if _flush_pending():
                env.cr.commit()
            try:
                rc = proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                rc = proc.wait()
        finally:
            for p in cleanup:
                try:
                    os.remove(p)
                except OSError:
                    pass
            env["aidoo.session"]._delete_routing_sid(ctx.get("routing_sid"))
            self._save_node_state(env, session, adapter)

        if stderr_reader is not None:
            stderr_reader.join(timeout=5)
        stderr = "".join(stderr_buf)
        # A CLI can exit 0 yet still print warnings to stderr — e.g. Codex noting
        # it dropped an MCP server that lost the startup race. That stderr is
        # discarded on the success path below, so surface it at debug level for
        # diagnosing "tools not available" turns without changing behavior.
        if stderr.strip():
            _logger.debug("AI assistant: %s (session %s) stderr:\n%s",
                          ctx["provider"], ctx["session_id"], stderr[:4000])

        # Fallback: some CLIs don't stream a final assistant message; recover it.
        fallback_rec = env["aidoo.message"]
        if not produced_text["any"] and session.state == "running":
            fallback = self._title_strip(
                session, tstate, adapter._post_run(ctx, rc, stderr))
            if fallback:
                fallback_rec = env["aidoo.message"].create({
                    "session_id": session.id, "role": "assistant", "body": fallback})
                self._emit_message(session, fallback_rec)
                produced_text["any"] = True

        # The fallback record is not in msg_map — include it explicitly.
        self._persist_turn_artifacts(
            env, session,
            env["aidoo.message"].browse(list(msg_map.values())) | fallback_rec)
        session.write({"last_run_pid": False, "last_run_host": False,
                       "turn_count": session.turn_count + 1})
        # Any tool call still marked "running" never received its result event
        # (CLI exited mid-tool, timed out, or was stopped). Settle it so the
        # chip doesn't spin forever once the frontend reloads.
        self._finalize_pending_tools(
            env, session, "done" if rc == 0 else "error", msg_map)
        if session.state == "running":
            if rc != 0:
                session.write({"state": "error", "last_error": stderr[:2000]})
                self._emit(session, {"kind": "error",
                                     "error": stderr[:500] or "CLI exited %s" % rc})
            else:
                session.write({"state": "done"})
                self._emit(session, {"kind": "done"})
        env.cr.commit()
        # Notify non-chat origins (scheduled agents, Discuss bot). A delivery
        # failure must never crash the worker or roll back the finished turn.
        try:
            session._deliver_result(rc == 0)
        except Exception:  # noqa: BLE001
            _logger.exception("AI assistant: result delivery failed")

    def _save_node_state(self, env, session, adapter):
        """After the CLI exits: save the conversation's resume state on the
        session and push a login the CLI refreshed mid-run, so the next turn can
        run on any node. Never raises — it must not change how the turn ends."""
        try:
            with env.cr.savepoint():
                cred_user = session._credential_user()
                session._store_cli_state(adapter, cred_user)
                adapter._cred_sync(cred_user, force=True)
        except Exception:  # noqa: BLE001
            _logger.warning("AI assistant: saving CLI state for session %s failed",
                            session.id, exc_info=True)

    # ------------------------------------------------------------------
    # Native (in-process) execution — no subprocess, no stdout pump.
    # The adapter's ``_run_stream`` generator yields the same ops the CLI
    # parser would; we apply them with the identical machinery, plus a
    # turn deadline checked between ops.
    # ------------------------------------------------------------------
    def _execute_native(self, env, session, ctx):
        adapter = self._adapter(session)
        _logger.info("AI assistant: native run provider=%s (session %s)",
                     ctx["provider"], ctx["session_id"])
        session.write({"last_run_host": socket.gethostname()})
        self._emit(session, {"kind": "started"})
        env.cr.commit()
        # There is no child to signal: a Stop (from this node or another) only
        # flips the session out of 'running', and the loop below notices.
        next_stop_check = time.time() + _STOP_CHECK_S
        stopped = False

        deadline = time.time() + ctx["timeout_s"]
        # Expose the wall-clock deadline so native adapters (and the HTTP clients
        # they drive) can cap their own retry/backoff budget instead of blocking
        # past the turn timeout inside a single op.
        ctx["deadline"] = deadline
        next_typing = time.time() + 40  # refresh the Discuss "typing…" indicator
        msg_map = {}
        produced_text = {"any": False}
        # Same text coalescing as the CLI path: one write/commit/bus message per
        # _STREAM_FLUSH_S batch instead of per token.
        pending = {"msg_id": None, "text": "", "since": 0.0}
        tstate = self._title_state(ctx)

        def _flush_pending():
            if not pending["text"]:
                return False
            op = {"op": "text", "msg_id": pending["msg_id"], "text": pending["text"]}
            pending["text"] = ""
            self._apply_op(env, session, op, msg_map, produced_text)
            return True

        stream = adapter._run_stream(env, session, ctx)
        try:
            try:
                for op in stream:
                    if time.time() > deadline:
                        raise TimeoutError("Run exceeded timeout")
                    if time.time() > next_stop_check:
                        next_stop_check = time.time() + _STOP_CHECK_S
                        _flush_pending()
                        env.cr.commit()  # a fresh snapshot sees the other node's write
                        session.invalidate_recordset(["state"])
                        # 'done' is the adapter's own done op, not a Stop.
                        if session.state not in ("running", "done"):
                            _logger.info("AI assistant: session %s stopped, ending "
                                         "its native run", ctx["session_id"])
                            stopped = True
                            break
                    dirty = False
                    if session.discuss_channel_id and time.time() > next_typing:
                        session._discuss_set_typing(True)
                        next_typing = time.time() + 40
                        dirty = True
                    for op in (self._title_filter(session, tstate, op) if op else ()):
                        if self._feed_text_op(op, pending):
                            if time.time() - pending["since"] >= _STREAM_FLUSH_S:
                                _flush_pending()
                                dirty = True
                        else:
                            _flush_pending()
                            self._apply_op(env, session, op, msg_map, produced_text)
                            dirty = True
                    if dirty:
                        env.cr.commit()
            finally:
                # Also on error/timeout, so partial output is not lost.
                for op in self._title_release(tstate, done=True):
                    if not self._feed_text_op(op, pending):
                        _flush_pending()
                        self._apply_op(env, session, op, msg_map, produced_text)
                if _flush_pending():
                    env.cr.commit()
        finally:
            # Ends the adapter's generator now (GeneratorExit at its yield), so a
            # stopped run makes no further model or tool calls.
            stream.close()
            if ctx.get("routing_sid"):
                env["aidoo.session"]._delete_routing_sid(ctx["routing_sid"])

        self._persist_turn_artifacts(
            env, session, env["aidoo.message"].browse(list(msg_map.values())))
        session.write({"last_run_pid": False, "last_run_host": False,
                       "turn_count": session.turn_count + 1})
        # An error op (yielded by the adapter) already set state="error" via
        # _apply_op; a stopped run settles its tool chips like a killed CLI does;
        # otherwise the turn is done.
        errored = stopped or session.state == "error"
        self._finalize_pending_tools(
            env, session, "error" if errored else "done", msg_map)
        if session.state == "running":
            session.write({"state": "done"})
            self._emit(session, {"kind": "done"})
        env.cr.commit()
        try:
            session._deliver_result(not errored)
        except Exception:  # noqa: BLE001
            _logger.exception("AI assistant: result delivery failed")

    # ------------------------------------------------------------------
    # Model-written conversation title (first turn only)
    # ------------------------------------------------------------------
    @staticmethod
    def _title_state(ctx):
        first = bool(ctx.get("is_first"))
        # ``active``: strip a title tag from complete text; ``hold``: still
        # inspecting the start of the stream.
        return {"active": first, "hold": first, "buf": "", "msg_id": None}

    def _title_set(self, session, title):
        """Rename the session from the model's title while it still carries the
        default name, and tell the open chat."""
        title = " ".join((title or "").split())[:80]
        if not title or session.name not in (_("New conversation"), False):
            return
        session.name = title
        self._emit(session, {"kind": "title", "name": title})

    def _title_strip(self, session, tstate, text):
        """Remove a leading title tag from complete (non-streamed) text."""
        if not tstate["active"] or not text:
            return text
        stripped = text.lstrip()
        if not stripped.startswith(TITLE_OPEN) or TITLE_CLOSE not in stripped:
            return text
        head, rest = stripped[len(TITLE_OPEN):].split(TITLE_CLOSE, 1)
        self._title_set(session, head)
        return rest.lstrip()

    def _title_filter(self, session, tstate, op):
        """Yield the ops to apply for ``op``, with the title tag consumed.

        Streamed text is held back only while it could still turn out to be the
        title tag (blank, a prefix of the opening tag, or an unclosed tag shorter
        than ``_TITLE_MAX_CHARS``); everything else passes through untouched, so
        the stored body and the streamed deltas never contain the tag."""
        if not tstate["active"]:
            yield op
            return
        kind = op.get("op")
        if kind != "text":
            yield from self._title_release(tstate)
            if kind == "done" and op.get("text"):
                op = dict(op, text=self._title_strip(session, tstate, op["text"]))
            yield op
            return
        if op.get("replace"):
            tstate["buf"] = ""
            yield dict(op, text=self._title_strip(session, tstate, op.get("text") or ""))
            return
        if not tstate["hold"] or not op.get("text"):
            yield op
            return
        if tstate["buf"] and tstate["msg_id"] != op.get("msg_id"):
            yield from self._title_release(tstate)
        tstate["msg_id"] = op.get("msg_id")
        tstate["buf"] += op["text"]
        stripped = tstate["buf"].lstrip()
        if not stripped or (len(stripped) < len(TITLE_OPEN)
                            and TITLE_OPEN.startswith(stripped)):
            return  # could still become the tag
        if stripped.startswith(TITLE_OPEN):
            if TITLE_CLOSE in stripped:
                head, rest = stripped[len(TITLE_OPEN):].split(TITLE_CLOSE, 1)
                self._title_set(session, head)
                tstate["buf"] = ""
                tstate["hold"] = False
                rest = rest.lstrip()
                if rest:
                    yield {"op": "text", "msg_id": op.get("msg_id"), "text": rest}
                return
            if len(stripped) <= _TITLE_MAX_CHARS:
                return  # tag still open
        yield from self._title_release(tstate, done=True)

    @staticmethod
    def _title_release(tstate, done=False):
        """Flush held text unchanged (a held prefix was not a title after all)."""
        if tstate["buf"]:
            yield {"op": "text", "msg_id": tstate["msg_id"], "text": tstate["buf"]}
            tstate["buf"] = ""
        if done:
            tstate["hold"] = False

    # ------------------------------------------------------------------
    # Apply one normalized op to the DB + bus
    # ------------------------------------------------------------------
    @staticmethod
    def _feed_text_op(op, pending):
        """Absorb a streamed text append into ``pending``; True if absorbed."""
        if (op.get("op") == "text" and not op.get("replace") and op.get("text")
                and (not pending["text"] or pending["msg_id"] == op.get("msg_id"))):
            if not pending["text"]:
                pending["msg_id"] = op.get("msg_id")
                pending["since"] = time.time()
            pending["text"] += op["text"]
            return True
        return False

    def _apply_op(self, env, session, op, msg_map, produced_text):
        kind = op.get("op")
        if kind == "session_id":
            if op.get("id") and session.cli_session_id != op["id"]:
                session.cli_session_id = op["id"]
        elif kind == "text":
            rec = self._get_msg(env, session, op.get("msg_id"), msg_map)
            text = op.get("text") or ""
            if text:
                # UTF-16 units, to match JS string length on the client.
                len_before = len((rec.body or "").encode("utf-16-le")) // 2
                rec.body = text if op.get("replace") else (rec.body or "") + text
                produced_text["any"] = True
                if op.get("replace"):
                    self._emit_message(session, rec)
                else:
                    self._emit_message(session, rec, delta=text, base_len=len_before)
        elif kind == "tool_use":
            rec = self._get_msg(env, session, op.get("msg_id"), msg_map)
            calls = list(rec.tool_calls or [])
            if not any(c.get("id") == op.get("id") for c in calls):
                calls.append({
                    "id": op.get("id"), "name": op.get("name"),
                    "input": op.get("input") or {}, "result": None,
                    "status": "running"})
                rec.tool_calls = calls
                self._emit_message(session, rec)
        elif kind == "tool_result":
            self._patch_tool_result(env, session, op, msg_map)
        elif kind == "done":
            # A final result event often repeats the full assistant text. Only
            # materialize it when nothing streamed this turn — otherwise it would
            # duplicate the message already built from the streamed text blocks.
            if op.get("text") and not produced_text["any"]:
                rec = self._get_msg(env, session, op.get("msg_id"), msg_map)
                rec.body = op["text"]
                produced_text["any"] = True
                self._emit_message(session, rec)
            session.write({"state": "done"})
            self._emit(session, {"kind": "done"})
        elif kind == "error":
            txt = op.get("text") or ""
            session.write({"state": "error", "last_error": txt[:2000]})
            self._emit(session, {"kind": "error", "error": txt[:500]})

    def _get_msg(self, env, session, cid, msg_map):
        """Get (or create) the assistant message record for a CLI message id.

        Providers that don't tag messages with ids share one per-turn record
        under the ``__default__`` key."""
        key = cid or "__default__"
        rec_id = msg_map.get(key)
        Msg = env["aidoo.message"]
        if rec_id:
            return Msg.browse(rec_id)
        rec = Msg.create({
            "session_id": session.id, "role": "assistant",
            "cli_msg_id": cid or False, "body": "", "tool_calls": False})
        msg_map[key] = rec.id
        return rec

    def _patch_tool_result(self, env, session, op, msg_map):
        tid = op.get("id")
        if not tid:
            return
        Msg = env["aidoo.message"]
        for rec_id in msg_map.values():
            rec = Msg.browse(rec_id)
            # Rebuild with fresh dicts so the assignment differs from the cached
            # value; mutating the cached list in place would make Odoo treat it
            # as unchanged and skip the DB write, leaving the chip stuck on
            # "running" once the frontend reloads from the DB.
            calls = [dict(c) for c in (rec.tool_calls or [])]
            changed = False
            for call in calls:
                if call.get("id") == tid:
                    call["result"] = (op.get("text") or "")[:4000]
                    call["status"] = "error" if op.get("is_error") else "done"
                    changed = True
            if changed:
                rec.tool_calls = calls
                self._emit_message(session, rec)

    def _finalize_pending_tools(self, env, session, status, msg_map=None):
        """Settle any tool calls left in the ``running`` state at turn end.

        A call stays ``running`` when its result event never streamed (CLI
        exited mid-tool, timed out, or was stopped). Flip those to a terminal
        status so the chip stops spinning. Scans this turn's records when
        ``msg_map`` is given, else every message in the session (error path)."""
        Msg = env["aidoo.message"]
        if msg_map is not None:
            recs = Msg.browse([r for r in msg_map.values()])
        else:
            recs = session.message_ids
        for rec in recs:
            # Rebuild with fresh dicts; mutating the cached list in place looks
            # unchanged to Odoo and the write would be skipped.
            calls = [dict(c) for c in (rec.tool_calls or [])]
            changed = False
            for call in calls:
                if call.get("status") not in ("done", "error"):
                    call["status"] = status
                    changed = True
            if changed:
                rec.tool_calls = calls
                self._emit_message(session, rec)

    def _persist_turn_artifacts(self, env, session, records):
        """Persist the turn's generated HTML blocks as artifact attachments and
        re-emit the updated messages so an open chat swaps its inline cards to
        the server-backed ones. Must never fail a finished turn."""
        try:
            for rec in records.exists()._persist_artifacts():
                self._emit_message(session, rec)
        except Exception:  # noqa: BLE001
            _logger.exception("AI assistant: artifact persistence failed")

    # ------------------------------------------------------------------
    # Bus
    # ------------------------------------------------------------------
    def _emit(self, session, payload):
        payload = dict(payload, session_id=session.id)
        session.user_id.partner_id._bus_send("aidoo", payload)

    def _emit_message(self, session, rec, delta=None, base_len=0):
        msg = rec._to_frontend()[0]
        if delta is not None:
            # Streamed append: ship only the new text; the client checks
            # base_len against its copy and the `done` reload restores the rest.
            msg = {k: v for k, v in msg.items() if k != "body"}
            msg["delta"] = delta
            msg["base_len"] = base_len
        self._emit(session, {"kind": "message", "message": msg})

    def _emit_notice(self, ctx, text):
        """Emit a transient ``notice`` bus event on its OWN committed cursor.

        A notice (e.g. "rate-limited, retrying in Ns…") must reach the client
        while the run worker is blocked in a backoff ``time.sleep`` — there is no
        commit on the worker's cursor during that wait, so we emit + commit on a
        separate short cursor (same pattern as the audit log). Best-effort: a
        failure here never disturbs the run. The notice is transient and not
        persisted as a message."""
        try:
            with Registry(ctx["dbname"]).cursor() as cr:
                env = api.Environment(cr, ctx["uid"], {})
                session = env["aidoo.session"].browse(ctx["session_id"])
                session.user_id.partner_id._bus_send(
                    "aidoo", {"kind": "notice", "text": text,
                              "session_id": session.id})
                cr.commit()
        except Exception:  # noqa: BLE001
            _logger.exception("AI assistant: notice emit failed")
