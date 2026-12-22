"""
TestCaseAgent — orchestration layer.

Wires the five agent layers together for a single test-case run:
  Perception  → agent.perception   (a11y tree → LLM text)
  Decision    → agent.prompt       (SYSTEM_PROMPT)
               agent.tools         (TOOLS)
               litellm             (LLM call)
  Action      → agent.base         (DeviceDriver protocol)
  Memory      → agent.memory       (AgentMemory)
  Verification→ agent.verifier     (LLMVerifier)

This file contains only the agent loop — no formatting, no prompt text,
no LLM provider logic, no memory management.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from agent.base import DeviceDriver
from agent.llm import ModelTarget, resilient_completion
from agent.memory import AgentMemory
from agent.perception import detect_elements_vlm
from agent.planner import generate_plan, generate_subgoals
from ws.portal_ws import connected_devices
from agent.prompt import SYSTEM_PROMPT, system_prompt_for_platform
from core.i18n import current_language, lang_directive
from agent.tools import TOOLS, tools_for_platform, SOURCE_TOOLS, KB_TOOLS, KB_READ_TOOLS
from agent.verifier import LLMVerifier
from core.test_parser import TestCaseData

logger = logging.getLogger(__name__)


def _readable_args(raw: str) -> str:
    """Tool-call arguments come back from the model as a JSON string with
    non-ASCII escaped (\\uXXXX). Re-serialize so CJK text shows as characters
    in the report/replay. Falls back to the raw string if it isn't valid JSON."""
    try:
        return json.dumps(json.loads(raw), ensure_ascii=False)
    except (ValueError, TypeError):
        return raw


def _redact_reference_args(fn_name: str, args: dict) -> dict:
    """Strip free-text *content* from a reference step so the agent reuses the
    step's structure, not its exact text.

    Navigation args (index, direction, package, key) are kept — they're useful
    structure. But the text typed by input_text (e.g. a generated joke) is
    content the agent should regenerate, not copy verbatim. Long string values
    are collapsed to a placeholder.
    """
    if not isinstance(args, dict):
        return args
    out = {}
    for k, v in args.items():
        if fn_name == "input_text" and k == "text":
            out[k] = "<text — generate fresh, do not copy>"
        elif isinstance(v, str) and len(v) > 24:
            out[k] = v[:24] + "…"
        else:
            out[k] = v
    return out


def _resize_screenshot(img_bytes: bytes) -> tuple[bytes, int, int]:
    """Downscale a screenshot to 50% of its original size.

    Returns (resized_bytes, new_width, new_height).
    The AI outputs pixels in this image. WebSocketDevice maps its actual
    dimensions back to device bounds (including odd sizes and older bridges).

    Falls back to (original_bytes, 0, 0) if Pillow is unavailable.
    """
    try:
        from PIL import Image  # type: ignore
        img = Image.open(io.BytesIO(img_bytes))
        w, h = img.size
        new_w, new_h = w // 2, h // 2
        img = img.resize((new_w, new_h), Image.LANCZOS)
        out = io.BytesIO()
        # JPEG at quality 65 is ~5-10x smaller than PNG with minimal visual loss
        img.convert("RGB").save(out, format="JPEG", quality=65, optimize=True)
        resized = out.getvalue()
        logger.debug("Screenshot resized %dx%d → %dx%d (%d→%d bytes, JPEG)",
                     w, h, new_w, new_h, len(img_bytes), len(resized))
        return resized, new_w, new_h
    except Exception as exc:
        logger.warning("Screenshot resize failed (%s) — sending original", exc)
        return img_bytes, 0, 0


def _annotate_screenshot(
    img_bytes: bytes,
    elements: list,
    screen_width: int,
    screen_height: int,
) -> bytes:
    """Annotate the screenshot with two layers for coordinate accuracy:

    1. Coordinate grid (always) — faint lines every 200 normalized units with
       axis labels, so the LLM can read off tap(x,y) values directly from the
       image instead of estimating by eye.  Crucial for canvas-rendered screens
       where the a11y tree is empty.

    2. Set-of-Marks dots (when a11y elements exist) — a blue numbered dot at
       each element's center so the LLM maps visual position → tap_element(index)
       instead of guessing coordinates.

    Returns the annotated PNG bytes, or the original bytes if Pillow is absent.
    """
    try:
        from PIL import Image, ImageDraw, ImageFont  # type: ignore
        img = Image.open(io.BytesIO(img_bytes)).convert("RGBA")
        iw, ih = img.size

        overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)

        # ── Try platform fonts (small) ────────────────────────────────────────
        small_font = None
        dot_font = None
        for fp in [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/Library/Fonts/Arial Bold.ttf",
            "/System/Library/Fonts/Helvetica.ttc",
            "/System/Library/Fonts/SFNSDisplay.ttf",
        ]:
            try:
                small_font = ImageFont.truetype(fp, size=max(10, iw // 80))
                dot_font   = ImageFont.truetype(fp, size=max(10, iw // 58))
                break
            except Exception:
                pass
        if small_font is None:
            try:
                small_font = ImageFont.load_default(size=max(10, iw // 80))
                dot_font   = ImageFont.load_default(size=max(10, iw // 58))
            except TypeError:
                small_font = dot_font = ImageFont.load_default()

        # ── Layer 1: coordinate grid (lines at 20%/40%/60%/80%, labeled in px) ──
        # Labels show the actual pixel coordinate in this half-size image so the
        # AI can read off coordinates directly and pass them to tap(x, y).
        for frac in (0.2, 0.4, 0.6, 0.8):
            px = int(frac * iw)
            label = str(px)
            draw.line([(px, 0), (px, ih)], fill=(200, 200, 200, 60), width=1)
            bb = draw.textbbox((0, 0), label, font=small_font)
            tw = bb[2] - bb[0]
            draw.text((px - tw // 2, 3), label, fill=(180, 180, 180, 180), font=small_font)
            draw.text((px - tw // 2, ih - (bb[3] - bb[1]) - 3), label,
                      fill=(180, 180, 180, 180), font=small_font)
        for frac in (0.2, 0.4, 0.6, 0.8):
            py = int(frac * ih)
            label = str(py)
            draw.line([(0, py), (iw, py)], fill=(200, 200, 200, 60), width=1)
            bb = draw.textbbox((0, 0), label, font=small_font)
            th = bb[3] - bb[1]
            draw.text((3, py - th // 2), label, fill=(180, 180, 180, 180), font=small_font)
            draw.text((iw - (bb[2] - bb[0]) - 3, py - th // 2), label,
                      fill=(180, 180, 180, 180), font=small_font)

        # ── Layer 2: SoM crosshair markers ────────────────────────────────────
        # Bright magenta CROSSHAIRS (+) — distinctive overlay style, NEVER
        # confused with in-game elements (games don't use bright magenta
        # crosshairs as collectibles). Number labeled next to the crosshair,
        # not inside a filled shape.
        if elements and screen_width and screen_height:
            sx = iw / screen_width
            sy = ih / screen_height
            n = len(elements)
            # Crosshair arm length — smaller when crowded
            arm = max(4, min(8, iw // 90)) if n <= 20 else max(3, iw // 120)
            stroke = (255, 0, 180, 230)       # bright magenta, high opacity
            stroke_outline = (255, 255, 255, 220)  # white halo for contrast

            for el in elements:
                cx, cy = el.get("cx", 0), el.get("cy", 0)
                if not cx and not cy:
                    continue
                ix = int(cx * sx)
                iy = int(cy * sy)
                label = str(el["index"])

                # White halo for contrast on dark/bright backgrounds
                draw.line([(ix - arm - 1, iy), (ix + arm + 1, iy)], fill=stroke_outline, width=3)
                draw.line([(ix, iy - arm - 1), (ix, iy + arm + 1)], fill=stroke_outline, width=3)
                # Magenta crosshair
                draw.line([(ix - arm, iy), (ix + arm, iy)], fill=stroke, width=1)
                draw.line([(ix, iy - arm), (ix, iy + arm)], fill=stroke, width=1)

                # Label OUTSIDE the crosshair — white text with black outline
                # so it's readable on any background
                bb = draw.textbbox((0, 0), label, font=small_font)
                lw, lh = bb[2] - bb[0], bb[3] - bb[1]
                lx, ly = ix + arm + 2, iy - lh - 1
                # Black outline
                for dx, dy in [(-1, 0), (1, 0), (0, -1), (0, 1)]:
                    draw.text((lx + dx, ly + dy), label, fill=(0, 0, 0, 200), font=small_font)
                # White text
                draw.text((lx, ly), label, fill=(255, 255, 255, 255), font=small_font)

        annotated = Image.alpha_composite(img, overlay).convert("RGB")
        out = io.BytesIO()
        annotated.save(out, format="JPEG", quality=70, optimize=True)
        annotated_bytes = out.getvalue()
        logger.debug(
            "Screenshot annotated: grid + %d SoM dots on %dx%d image",
            len(elements), iw, ih,
        )
        return annotated_bytes
    except Exception as exc:
        logger.warning("Screenshot annotation failed (%s) — sending original", exc)
        return img_bytes


# ── A11y tree quality check ──────────────────────────────────────────────────

# Tree is "sufficient" for text-only mode when element count is in the sweet spot:
# - Too few (< 3): empty/weak tree (Canvas/H5/game), need visual
# - Sweet spot (3-20): clean standard UI, text is enough
# - Too many (> 20): complex page with many overlays/lists, visual confirmation helps avoid ambiguity
_MIN_TAPPABLE_ELEMENTS = 3
_MAX_ELEMENTS_FOR_TEXT_ONLY = 20
_STEPS_BETWEEN_SCREENSHOTS = 3  # force a screenshot every N text-only steps for safety

def _is_tree_sufficient(elements: list) -> bool:
    """Check if the a11y tree is in the sweet spot for text-only decisions.

    Returns False (= need screenshot) when:
      - Too few elements (empty tree, Canvas/game/H5)
      - Too many elements (complex page with dialogs/lists stacked — visual disambiguates)
    """
    n = len(elements)
    if n < _MIN_TAPPABLE_ELEMENTS:
        return False
    if n > _MAX_ELEMENTS_FOR_TEXT_ONLY:
        return False
    return True


# Actions that need extra time for the screen to settle.
# tap_element/tap include a 0.35s transient capture inside the dispatch loop,
# so post-action delay only covers the remaining settle time (~0.9s).
_POST_ACTION_DELAYS: dict = {
    "start_app": 2.5,
    "global_action": 1.5,
    "tap_element": 0.9,   # total settle ≈ 0.35 (transient) + 0.9 = 1.25s
    "tap": 0.9,
}
# Actions that are nearly instantaneous (no screen change expected)
_FAST_ACTIONS = frozenset({"input_text", "press_key", "scroll", "swipe"})


# These tools do not change the screen. A wait already observes its own delay.
_NO_SETTLE = frozenset({
    "wait", "list_packages", "remember", "request_screenshot",
    "search_knowledge", "read_knowledge", "search_source", "read_source", "glob_source",
})


def _settle_delay(actions: list[str], default: float) -> float:
    if default <= 0:
        return 0.0
    changes = [name for name in actions if name not in _NO_SETTLE]
    if not changes:
        return 0.0
    slow = max(_POST_ACTION_DELAYS.get(name, 0.0) for name in changes)
    if slow:
        return slow
    return 0.3 if all(name in _FAST_ACTIONS for name in changes) else default


@dataclass
class StepLog:
    step: int
    thought: str
    action: str          # e.g. "tap_element({'index': 7})"
    action_result: str   # e.g. "Tapped element 7 at (550,200)"
    screenshot_b64: str  # annotated screenshot shown to the LLM this step
    # Token usage
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    # Timing (milliseconds)
    perception_ms: int = 0
    llm_ms: int = 0
    action_ms: int = 0
    # Subgoal context (set by subagent orchestrator, None for single-agent runs)
    subgoal_index: Optional[int] = None
    subgoal_desc: str = ""


@dataclass
class CaseResult:
    status: str           # pass / fail / error / skip
    reason: str
    steps: int
    screenshot_b64: str = ""
    log: str = ""
    action_history: list = field(default_factory=list)  # structured records for DB persistence
    step_logs: list = field(default_factory=list)        # list[StepLog] for replay
    total_tokens: int = 0


class TestCaseAgent:
    def __init__(
        self,
        device: DeviceDriver,
        provider: str,
        model: str,
        api_key: str = "",
        api_base: str = "",
        max_steps: int = 20,
        step_delay: float = 1.0,
        log_callback=None,  # async callable(str)
        verifier_provider: str = "",
        verifier_model: str = "",
        verifier_api_key: str = "",
        verifier_api_base: str = "",
        reference_examples: Optional[list] = None,  # starred action records from past runs
        lessons_learned: Optional[list] = None,  # negative experiences from past runs
        fallbacks: Optional[list] = None,  # list[ModelTarget] for resilient_completion
        allow_subagents: bool = True,  # decompose complex tasks into sub-agents
        loop_task: bool = False,  # inherently repetitive task (quiz/bulk) — skip L4 backstop
        project_kb_roots: Optional[list] = None,  # extra KB dirs from a Project Profile
        source_root: str = "",  # app source root for search_source/read_source tools
        kb_search_cmd: str = "",  # project KB search CLI from the profile (project-specific)
        language: str = "",  # AI output language; defaults to the global setting
        login_context=None,
        target_package: str = "",  # the app under test — tell the agent which app to launch
        previous_context: str = "",
    ):
        self.previous_context = previous_context
        self.login_context = login_context
        self.device = device
        self.platform = getattr(device, "platform", "android")
        self.provider = provider
        self.project_kb_roots: list = project_kb_roots or []
        self.source_root: str = source_root or ""
        self.kb_search_cmd: str = kb_search_cmd or ""
        self.target_package: str = target_package or ""
        self.language: str = language or current_language()
        # Conditionally expose extra tools based on the matched Project Profile.
        self._tools = tools_for_platform(self.platform)
        if self.source_root:
            self._tools += SOURCE_TOOLS
        # search_knowledge is always available: it queries local features +
        # dictated notes (always present) and the project CLI when configured.
        if login_context:
            self._tools.append({"type": "function", "function": {
                "name": "input_test_credential",
                "description": "Fill the selected test account credential into the focused login field. Focus the field first. No raw credential is returned.",
                "parameters": {"type": "object", "properties": {
                    "field": {"type": "string", "enum": ["username", "password", "verification_code"]},
                    "clear": {"type": "boolean", "default": False},
                }, "required": ["field"]},
            }})
        self._tools += KB_TOOLS
        if self.project_kb_roots:  # KB docs on disk → can read full docs
            self._tools += KB_READ_TOOLS
        self.model = model
        self.api_key = api_key
        self.api_base = api_base
        self.max_steps = max_steps
        self.step_delay = step_delay
        self.log_callback = log_callback
        self.allow_subagents = allow_subagents and not login_context
        self.loop_task = loop_task
        self.fallbacks: list = fallbacks or []
        self._primary = ModelTarget(provider, model, api_key, api_base)
        # Verifier uses its own model if configured, otherwise falls back to the agent model.
        v_provider = verifier_provider or provider
        v_model = verifier_model or model
        v_key = verifier_api_key or api_key
        v_base = verifier_api_base or api_base
        self._verifier = LLMVerifier(v_provider, v_model, v_key, v_base, fallbacks=self.fallbacks, language=self.language)
        self._reference_examples: list = reference_examples or []
        self._lessons_learned: list = lessons_learned or []

    async def _log(self, msg: str) -> None:
        if self.login_context:
            msg = self.login_context.redact(msg)
        logger.info(msg)
        # Keep KB audit lines in the saved report as well as the live stream.
        if msg.lstrip().startswith("📚 KB") and hasattr(self, "_kb_audit_logs"):
            self._kb_audit_logs.append(msg)
        if self.log_callback:
            await self.log_callback(msg)

    async def _summarize(self, text: str) -> str:
        """Compress a block of old conversation messages into a brief summary.

        Uses the same LLM provider but with a lightweight prompt.
        """
        if self.login_context:
            text = self.login_context.redact(text)
        base_kwargs: dict[str, Any] = {
            "messages": [
                {"role": "system", "content": (
                    "Summarize the following Android test agent interaction into a brief "
                    "paragraph (3-5 sentences). Focus on: which screens were visited, "
                    "which actions succeeded or failed, and what the agent discovered. "
                    "Be concise and factual."
                )},
                {"role": "user", "content": text},
            ],
            "temperature": 0.2,
            "max_tokens": 300,
        }
        response = await resilient_completion(
            primary=self._primary, base_kwargs=base_kwargs,
            fallbacks=self.fallbacks, timeout=30.0, log=self._log,
        )
        return (response.choices[0].message.content or "").strip()

    def _build_llm_kwargs(self, messages: list) -> dict[str, Any]:
        """Model-agnostic completion kwargs (model/api_key injected per target)."""
        return {
            "messages": self.login_context.redact(messages) if self.login_context else messages,
            "tools": self._tools,
            "tool_choice": "auto",
        }

    async def _dispatch(self, fn_name: str, args: dict) -> str:
        """Execute a tool call on the device. Does not handle mark_done."""
        if fn_name == "input_test_credential":
            if not self.login_context or args.get("field") not in {"username", "password", "verification_code"}:
                return "ERROR: No selected credential available"
            if not self.device.keyboard_visible:
                return "ERROR: Focus the correct login field first"
            if args["field"] == "password" and self.login_context.login_mode not in {"password", "email"}:
                return "ERROR: Selected account uses verification-code login, not password login"
            if args["field"] == "verification_code" and self.login_context.login_mode != "phone":
                return "ERROR: Selected account does not use phone verification-code login"
            value = getattr(self.login_context, args["field"])
            if not value:
                return "ERROR: Credential unavailable; configure a usable credential in project test accounts"
            # Device response/errors may echo input; never let it enter model history.
            try:
                await self.device.input_text(value, args.get("clear", False))
            except Exception as exc:
                return self.login_context.redact(f"ERROR: Credential input failed: {exc}")
            return f"Filled selected account {args['field']} (value hidden)"
        if fn_name == "tap_element":
            return await self.device.tap_element(args["index"])
        if fn_name == "tap":
            return await self.device.tap(args["x"], args["y"])
        if fn_name == "swipe":
            return await self.device.swipe(
                args["x1"], args["y1"], args["x2"], args["y2"],
                args.get("duration_ms", 500),
            )
        if fn_name == "input_text":
            if not self.device.keyboard_visible:
                return (
                    "ERROR: Keyboard not visible — the text input is not focused. "
                    "Call tap_element() on the text field first, then call input_text()."
                )
            return await self.device.input_text(args["text"], args.get("clear", False))
        if fn_name == "press_key":
            return await self.device.press_key(args["key"])
        if fn_name == "global_action":
            return await self.device.global_action(args["action"])
        if fn_name == "scroll":
            return await self.device.scroll(args["direction"], args.get("distance", "medium"))
        if fn_name == "start_app":
            return await self.device.start_app(args["package"], args.get("activity", ""))
        if fn_name == "install_apk":
            return await self.device.install_apk(args["url"])
        if fn_name == "list_packages":
            packages = await self.device.list_packages()
            if not packages:
                return "No packages found (device may not support this query)"
            return (
                "Installed apps (App Name | package — call start_app with the package):\n"
                + "\n".join(sorted(packages))
            )
        if fn_name == "wait":
            secs = min(float(args.get("seconds", 2)), 10)
            await asyncio.sleep(secs)
            return f"Waited {secs:.1f}s"
        if fn_name == "search_source":
            from core.source_search import search_source
            return await asyncio.to_thread(
                search_source, self.source_root, args.get("query", ""),
                int(args.get("context", 2) or 2), args.get("glob", "") or "",
            )
        if fn_name == "glob_source":
            from core.source_search import glob_source
            return await asyncio.to_thread(glob_source, self.source_root, args.get("pattern", ""))
        if fn_name == "search_knowledge":
            kb_raw, kb_log = await self._retrieve_kb(args.get("query", ""))
            await self._log(f"  📚 KB search: {kb_log}")
            return kb_raw or "No knowledge found for that query."
        if fn_name == "read_knowledge":
            from core.kb_search import read_kb_doc
            text = await asyncio.to_thread(read_kb_doc, self.project_kb_roots, args.get("path", ""), self.platform)
            status = "excluded" if text.startswith("KB doc excluded:") else "read"
            await self._log(f"  📚 KB {status} [platform={self.platform}]: {args.get('path', '')} ({len(text)} chars)")
            return text
        if fn_name == "read_source":
            from core.source_search import read_source
            return await asyncio.to_thread(
                read_source, self.source_root, args.get("path", ""),
                int(args.get("offset", 1) or 1), int(args.get("limit", 400) or 400),
            )
        return f"Unknown tool: {fn_name}"

    async def _read_ui_state(self) -> tuple[str, list]:
        try:
            return await self.device.get_ui_state()
        except Exception as exc:
            await self._log(f"UI state fetch failed (screenshot only): {exc}")
            return "", []

    async def _retrieve_kb(self, query: str) -> tuple[str, str]:
        """Retrieve knowledge with project-CLI preference and local fallback.

        A successful project CLI result replaces direct scanning of the same
        project's KB roots, avoiding duplicate context. Local test feature docs
        and dictated notes still participate. If the CLI is unavailable or
        returns an error, its diagnostic is discarded and project Markdown is
        searched as a fallback.
        """
        kb_parts: list[str] = []
        platform = getattr(self, "platform", "android")
        kb_logs: list[str] = [f"platform={platform}, query={query}"]
        project_cli_has_results = False
        if self.kb_search_cmd:
            try:
                from core.kb_search import run_kb_search_result
                project_result = await asyncio.to_thread(
                    run_kb_search_result, self.kb_search_cmd, query, 10, platform
                )
                if project_result.excluded:
                    kb_logs.append(f"排除其他平台 {project_result.excluded} 条")
                if project_result.succeeded and project_result.text:
                    kb_parts.append(project_result.text)
                    kb_logs.append(f"项目检索 `{self.kb_search_cmd}`")
                    kb_logs.extend(project_result.sources)
                    project_cli_has_results = True
                elif project_result.error:
                    kb_logs.append(f"项目检索 `{self.kb_search_cmd}` 失败，已回退")
                else:
                    kb_logs.append(f"项目检索 `{self.kb_search_cmd}` 无结果，已回退")
            except Exception as exc:
                logger.warning("Project KB search failed; using Markdown fallback: %s", exc)
                kb_logs.append(f"项目检索 `{self.kb_search_cmd}` 异常，已回退")
        try:
            from agent.test_kb import search_feature
            matches: list = []
            # The CLI already searched the project KB when it returned results;
            # only scan those roots when the CLI failed or found nothing.
            fallback_roots = [] if project_cli_has_results else self.project_kb_roots
            local_raw = search_feature(query, extra_roots=fallback_roots, matches_out=matches, platform=platform)
            if local_raw and matches:
                kb_parts.append(local_raw)
                _src = {"project": "项目", "note": "笔记"}
                kb_logs.append(", ".join(f"{m['title']}「{_src.get(m['source'], '本地')}」 {m.get('path', '')}" for m in matches))
        except Exception as exc:
            logger.warning("Local/project Markdown KB search failed: %s", exc)
        if not kb_parts:
            kb_logs.append("无匹配知识")
        return "\n\n---\n\n".join(kb_parts), " + ".join(kb_logs)

    async def run(self, case: TestCaseData) -> CaseResult:
        result = await self._run(case)
        return self.login_context.redact(result) if self.login_context else result

    async def _run(self, case: TestCaseData) -> CaseResult:
        self._kb_audit_logs = []
        await self._log(f"▶ Starting: {case.path} | expected: {case.expected}")
        # ── User-defined checkpoints (strict) ────────────────────────
        # When the test author provided explicit (action → expected) pairs
        # in the source file, treat each pair as a SubGoal and run them
        # with strict failure semantics (first miss = case fails).  We
        # skip the LLM planner here on purpose: the author already chose
        # the granularity.
        if getattr(case, "steps", None):
            from agent.planner import SubGoal
            from agent.subagent import run_with_subagents
            await self._log(
                f"  ✅ {len(case.steps)} user-defined checkpoints — strict mode"
            )
            cp_subgoals = [
                SubGoal(
                    index=i + 1,
                    description=s.action,
                    success_criteria=s.expected,
                    expected_steps=5,
                )
                for i, s in enumerate(case.steps)
            ]
            return await run_with_subagents(self, case, cp_subgoals, strict=True)

        # ── Subagent routing (Phase 2) ───────────────────────────────
        # Complex tasks are decomposed into SubGoals, each executed by an
        # isolated sub-agent with its own AgentMemory (Hermes-style).
        # Skipped in batch mode: each batch leaf is a small, single-page check
        # and should NOT be re-decomposed (that over-thinks + re-navigates).
        try:
            subgoals = (
                await generate_subgoals(
                    case.path, case.expected,
                    self.provider, self.model,
                    self.api_key, self.api_base,
                    fallbacks=self.fallbacks,
                    language=self.language,
                    platform=self.platform,
                )
                if self.allow_subagents else None
            )
            if subgoals and len(subgoals) >= 2:
                from agent.subagent import run_with_subagents
                return await run_with_subagents(self, case, subgoals)
        except Exception as e:
            await self._log(f"  Subagent routing skipped: {e}")

        # Only the executing agent needs knowledge and reference examples.
        # Keep previous results out of the planner's complexity heuristic and KB query.
        goal = (
            f"Test context: {case.path}\n"
            f"Expected result to verify: {case.expected}"
        )
        if self.previous_context:
            goal = f"[Previous context: {self.previous_context}]\n\n{goal}"
        ref_message = ""
        if self._reference_examples:
            ref_lines = [
                f"[Reference: a previous successful run took {len(self._reference_examples)} steps]"
            ]
            for r in self._reference_examples[:8]:  # cap at 8 steps
                thought = r.get("thought", "")
                thought_part = f' 💭 "{thought}"' if thought else ""
                # Redact free-text content (e.g. a generated joke) so the agent
                # reuses the STRUCTURE of the step, not the exact text — otherwise
                # it copies last run's input verbatim every time.
                safe_args = _redact_reference_args(r.get("fn_name", ""), r.get("args", {}))
                ref_lines.append(
                    f"  Step {r['step']}:{thought_part} → {r['fn_name']}({safe_args}) → {r['result']}"
                )
            if len(self._reference_examples) > 8:
                ref_lines.append(f"  … ({len(self._reference_examples) - 8} more steps omitted)")
            ref_lines.append(
                "Use this as a soft guide — look for similar elements by text/id, "
                "but adapt to the actual current UI. Do NOT copy indices blindly."
            )
            ref_message = "\n".join(ref_lines)

        # Build lessons message from past negative experiences
        lessons_message = ""
        if self._lessons_learned:
            lessons_lines = [
                "[Lessons from past runs — AVOID these mistakes]",
            ]
            for i, lesson in enumerate(self._lessons_learned[:5], 1):
                lessons_lines.append(f"  {i}. {lesson}")
            lessons_message = "\n".join(lessons_lines)

        # ── Knowledge lookup — inject feature-specific knowledge ──────────
        # Skip a boilerplate expected (e.g. quick-run default "任务完成") so it
        # doesn't pollute retrieval by matching any doc mentioning "任务".
        _BOILERPLATE = {"", "任务完成", "完成", "成功", "通过", "pass", "ok", "done"}
        exp = "" if case.expected.strip() in _BOILERPLATE else case.expected
        # Prefer the clean retrieval text when provided (tree/DFS runs set `path`
        # to a verbose instruction — see TestCaseData.retrieval_query). Otherwise
        # the path itself is already a focused query (legacy single cases).
        kb_query = (getattr(case, "retrieval_query", "") or f"{case.path} {exp}").strip()
        kb_message = ""
        # Seed the agent with the most relevant knowledge up front. The same
        # retrieval is also exposed as the search_knowledge tool, so the agent
        # can re-query on demand when it gets stuck mid-run.
        kb_raw, kb_log = await self._retrieve_kb(kb_query)  # kb_raw also feeds the planner
        if kb_raw:
            kb_message = (
                "[Test Knowledge — feature-specific reference]\n\n"
                "Domain knowledge about the feature you're testing — entry paths, key "
                "elements, expected UI, known pitfalls. Adapt to the actual UI state.\n\n"
                + kb_raw
            )

        if kb_message:
            await self._log(f"  📚 KB loaded ({len(kb_message)} chars): {kb_log}")
        else:
            await self._log(f"  📚 KB lookup: {kb_log}")

        # ── Planner (Phase 1 fallback for moderately complex tasks) ──
        plan_message = ""
        try:
            plan_text = await generate_plan(
                case.path, case.expected,
                self.provider, self.model,
                self.api_key, self.api_base,
                fallbacks=self.fallbacks,
                kb_context=kb_raw,
                language=self.language,
                platform=self.platform,
            )
            if plan_text:
                await self._log(f"  📋 Plan generated:\n{plan_text}")
                plan_message = f"[Execution Plan]\n{plan_text}\n\nFollow this plan step by step. Adapt to the actual UI — the plan describes WHAT to do, not exact element indices."
        except Exception as e:
            await self._log(f"  Planner skipped: {e}")

        init_messages = [
            {"role": "system", "content": system_prompt_for_platform(self.platform) + lang_directive(self.language)},
            {"role": "user", "content": goal},
        ]
        init_messages.append({"role": "user", "content":
            f"[Device platform] {self.platform}. Use this platform's implementation and shared business rules; "
            "do not follow another platform's navigation or native APIs."})
        connection = connected_devices.get(getattr(self.device, "device_id", ""))
        if connection and connection.connection_type == "browser_usb":
            init_messages.append({"role": "user", "content": (
                "[Device capabilities] This device uses browser USB ADB. Screenshots, UI tree, "
                "tap, swipe, key events, app launch/stop and package listing are supported. "
                "Text input only supports printable ASCII without percent signs, with clear=false. "
                "Unicode input, automatic text clearing, recording, APK installation and media are unsupported. "
                "If the task needs an unsupported operation, report the limitation rather than retry it."
            )})
        # The app under test is known (from the suite's app_package / Project
        # Profile) — tell the agent explicitly so it launches the RIGHT app
        # instead of guessing from the installed-package list.
        if self.target_package:
            init_messages.append({"role": "user", "content": (
                f"[Target app] The app under test is package `{self.target_package}`. "
                f"Unless it is already in the foreground, your FIRST action must be "
                f"start_app(\"{self.target_package}\"). Do NOT guess the app from the "
                f"installed-packages list — this package is authoritative."
            )})
        if self.login_context:
            init_messages.append({"role": "user", "content": self.login_context.prompt()})
        if kb_message:
            init_messages.append({"role": "user", "content": kb_message})
        if ref_message:
            init_messages.append({"role": "user", "content": ref_message})
        if lessons_message:
            init_messages.append({"role": "user", "content": lessons_message})
        if plan_message:
            init_messages.append({"role": "user", "content": plan_message})
        memory = AgentMemory(messages=init_messages, pinned_count=len(init_messages))
        steps = 0
        verify_fail_count = 0  # circuit breaker — auto-fail after N verify rejections
        _MAX_VERIFY_FAILS = 3
        no_action_streak = 0  # consecutive steps where the model emitted no tool call
        _MAX_NO_ACTION = 5
        last_screenshot_b64 = ""
        llm_img_b64 = ""
        log_lines: list[str] = [goal, *self._kb_audit_logs]
        self._kb_audit_logs = log_lines
        step_logs_list: list[StepLog] = []
        _step_screenshot_b64 = ""   # screenshot sent to LLM this step
        _step_thought = ""          # LLM reasoning text this step
        _step_tokens = (0, 0, 0)    # (prompt, completion, total) per step
        _step_perception_ms = 0
        _step_llm_ms = 0
        _step_action_ms = 0
        _case_total_tokens = 0
        _steps_without_screenshot = 0  # force screenshot every N text-only steps
        _force_screenshot_next = False # set by request_screenshot tool
        _screenshot_requests_used = 0  # rate limit: max 3 per case
        _MAX_SCREENSHOT_REQUESTS = 3
        _last_action_screenshot_b64 = ""  # transient screenshot after most recent tap (has toast/animation)

        try:
            while steps < self.max_steps:
                await self._log(f"── Step {steps + 1}/{self.max_steps} ──────────────────────")
                log_lines.append(f"[Step {steps + 1}]")

                # ── Perception ────────────────────────────────────────────────
                _t0 = time.monotonic()
                for capture in range(2):
                    img_bytes = None
                    last_err = None
                    attempt = 0
                    while attempt < 3:  # initial + 2 retries (disconnect waits don't count)
                        try:
                            img_bytes = await self.device.screenshot()
                            break
                        except Exception as e:
                            last_err = e
                            # Device dropped — on aggressive OEMs (MIUI) the backgrounded
                            # Portal's main thread is frozen, so its reconnect timer is
                            # delayed and reconnection can take ~2 min. Wait that long
                            # instead of failing the case; a reconnect doesn't consume a
                            # retry attempt.
                            if "not connected" in str(e).lower() and hasattr(self.device, "wait_until_connected"):
                                await self._log("Device dropped — waiting up to 150s for reconnect…")
                                if await self.device.wait_until_connected(150.0):
                                    await self._log("Device reconnected — retrying screenshot")
                                    continue
                                await self._log("Device did not reconnect within 150s — giving up")
                                break
                            attempt += 1
                            if attempt < 3:
                                await self._log(f"Screenshot failed ({e}) — retry {attempt}/2 after 2s")
                                await asyncio.sleep(2.0)
                            else:
                                await self._log(f"Screenshot failed after 3 attempts: {e}")
                    if img_bytes is None:
                        return CaseResult(
                            status="error", reason=f"Screenshot failed: {last_err}",
                            steps=steps, log="\n".join(log_lines),
                            step_logs=step_logs_list,
                        )
                    # Overlap local image work with the state RPC, never two device commands.
                    (resized_bytes, img_w, img_h), (ui_text, _ui_elements) = await asyncio.gather(
                        asyncio.to_thread(_resize_screenshot, img_bytes),
                        self._read_ui_state(),
                    )

                    if capture or "ProgressBar" not in ui_text:
                        break
                    # A state-only probe avoids repeated screenshot throttling.
                    # Always refresh the image and indices together after loading.
                    await self._log("  ⏳ Loading detected — checking for readiness…")
                    await asyncio.sleep(0.4)
                    probe_start = time.monotonic()
                    try:
                        probe, _ = await asyncio.wait_for(self._read_ui_state(), timeout=1.6)
                    except asyncio.TimeoutError:
                        continue  # The probe used up the remaining settle budget.
                    if not probe or "ProgressBar" in probe:
                        await asyncio.sleep(max(0.0, 1.6 - (time.monotonic() - probe_start)))

                last_screenshot_b64 = base64.b64encode(img_bytes).decode()
                if hasattr(self.device, 'set_model_image_size'):
                    self.device.set_model_image_size(img_w, img_h)

                # VLM fallback: detect elements visually when a11y tree is empty
                if not _ui_elements:
                    try:
                        resized_b64 = base64.b64encode(resized_bytes).decode()
                        vlm_text, vlm_elements = await detect_elements_vlm(
                            resized_b64, img_w, img_h,
                            self.provider, self.model,
                            self.api_key, self.api_base,
                            fallbacks=self.fallbacks,
                            platform=self.platform,
                        )
                        if vlm_elements:
                            _ui_elements = vlm_elements
                            # Prepend device state if we have it, append VLM elements
                            if ui_text:
                                ui_text = ui_text.split("[UI Elements]")[0] + vlm_text
                            else:
                                ui_text = vlm_text
                            await self._log(f"  👁 VLM detected {len(vlm_elements)} elements (no a11y tree)")
                    except Exception as vlm_e:
                        await self._log(f"  VLM fallback failed: {vlm_e}")

                if self.login_context:
                    ui_text = self.login_context.redact(ui_text)

                # Annotate screenshot only when we'll send it to the LLM.
                # For text-only steps, save the raw resized screenshot for replay only.
                tree_ok_pre = _is_tree_sufficient(_ui_elements)
                will_send_image = (
                    not tree_ok_pre
                    or steps == 0
                    or _steps_without_screenshot >= _STEPS_BETWEEN_SCREENSHOTS
                    or _force_screenshot_next
                )
                if will_send_image:
                    annotated = await asyncio.to_thread(
                        _annotate_screenshot,
                        resized_bytes, _ui_elements,
                        self.device.screen_width, self.device.screen_height,
                    )
                    llm_img_b64 = base64.b64encode(annotated).decode()
                    llm_image_mime = 'image/png' if annotated.startswith(b'\x89PNG\r\n\x1a\n') else 'image/jpeg'
                else:
                    llm_img_b64 = base64.b64encode(resized_bytes).decode()
                    llm_image_mime = 'image/png' if resized_bytes.startswith(b'\x89PNG\r\n\x1a\n') else 'image/jpeg'
                _step_screenshot_b64 = llm_img_b64  # save for StepLog (always)
                _step_perception_ms = int((time.monotonic() - _t0) * 1000)

                # Log first meaningful line of UI state (app/screen info)
                # and record current Activity for page-stuck detection.
                current_activity = ""
                if ui_text:
                    ui_summary = ""
                    for ln in ui_text.splitlines():
                        ln_stripped = ln.strip()
                        if not ln_stripped or ln_stripped == "[Device State]":
                            continue
                        if not ui_summary:
                            ui_summary = ln_stripped
                        if ln_stripped.startswith("Page:"):
                            # e.g. "Page: CreateRoomActivity (full: com.example.xxx)"
                            import re as _re
                            m = _re.match(r"Page:\s*(\S+)", ln_stripped)
                            if m:
                                current_activity = m.group(1)
                    if ui_summary:
                        await self._log(f"  📱 {ui_summary}")

                # ── Memory ────────────────────────────────────────────────────
                memory.drop_old_images()
                memory.record_activity(current_activity)

                # Inject "Recent pages" trail into [Device State] — helps agent
                # understand navigation history without needing real Activity stack.
                if len(memory._activity_history) >= 2 and ui_text:
                    recent = memory._activity_history[-5:]
                    # Deduplicate consecutive duplicates
                    trail = []
                    for a in recent:
                        short = a.rsplit(".", 1)[-1]
                        if not trail or trail[-1] != short:
                            trail.append(short)
                    if len(trail) >= 2:
                        trail_line = f"  Recent pages: {' → '.join(trail)}"
                        # Insert right after "Page:" line if present, else after "App:"
                        lines = ui_text.split("\n")
                        inserted = False
                        for i, ln in enumerate(lines):
                            if ln.strip().startswith("Page:"):
                                lines.insert(i + 1, trail_line)
                                inserted = True
                                break
                        if not inserted:
                            for i, ln in enumerate(lines):
                                if ln.strip().startswith("App:"):
                                    lines.insert(i + 1, trail_line)
                                    inserted = True
                                    break
                        if inserted:
                            ui_text = "\n".join(lines)

                # Record a fingerprint of the screen seen this step. Combined
                # with action signatures in is_stuck(), this distinguishes a
                # genuine loop (same action + frozen screen) from real progress
                # (same action but the screen keeps changing, e.g. quiz answers).
                memory.record_state(ui_text)

                # Decide whether to include screenshot or go text-only.
                # Rich a11y tree → text-only (save ~60% tokens, 2-3x faster).
                # Weak/empty tree, first step, or periodic check → include image.
                tree_ok = _is_tree_sufficient(_ui_elements)
                _was_agent_requested = _force_screenshot_next
                need_screenshot = (
                    not tree_ok                                          # weak tree (game/H5/Canvas)
                    or steps == 0                                        # first step always needs visual
                    or _steps_without_screenshot >= _STEPS_BETWEEN_SCREENSHOTS  # periodic visual check
                    or _force_screenshot_next                            # agent requested via request_screenshot tool
                )
                # Consume the forced-screenshot flag after use
                if _force_screenshot_next and need_screenshot:
                    _force_screenshot_next = False

                if need_screenshot:
                    step_text = memory.build_step_text(steps, ui_text, img_w, img_h)
                    memory.messages.append({
                        "role": "user",
                        "content": [
                            {"type": "text", "text": step_text},
                            {"type": "image_url", "image_url": {
                                "url": f"data:{llm_image_mime};base64,{llm_img_b64}"
                            }},
                        ],
                    })
                    _steps_without_screenshot = 0
                    if _was_agent_requested:
                        await self._log("  📷 Screenshot included (agent requested)")
                    elif steps > 0 and tree_ok:
                        await self._log("  📷 Periodic screenshot check")
                    elif not tree_ok:
                        n = len(_ui_elements)
                        if n < _MIN_TAPPABLE_ELEMENTS:
                            await self._log(f"  📷 Screenshot included (weak a11y tree, {n} elements)")
                        else:
                            await self._log(f"  📷 Screenshot included (complex page, {n} elements)")
                else:
                    # Text-only: no image, much faster and cheaper
                    step_text = memory.build_step_text(steps, ui_text, 0, 0)  # no img dimensions
                    memory.messages.append({
                        "role": "user",
                        "content": step_text,
                    })
                    _steps_without_screenshot += 1
                    await self._log(f"  📝 Text-only step ({len(_ui_elements)} elements, skip screenshot)")

                await memory.compress(self._summarize)

                # ── Backstop: force-fail only on a genuine loop ──────────────
                # is_stuck() now requires BOTH the action AND the screen to be
                # frozen, so recovery_level only climbs on a real loop — never
                # on tasks that repeat one action while making progress (quiz,
                # bulk like, pagination). We no longer force back/restart; the
                # agent is trusted to break out, guided by the prompt warning.
                # loop_task cases skip even this backstop and rely on max_steps.
                if memory.recovery_level >= 4 and not self.loop_task:
                    await self._log("  🛑 Auto-recovery: forcing fail after prolonged stuck")
                    return CaseResult(
                        status="fail",
                        reason="Agent stuck in loop — auto-terminated",
                        steps=steps + 1,
                        screenshot_b64=last_screenshot_b64,
                        log="\n".join(log_lines),
                        action_history=list(memory.action_records),
                        step_logs=step_logs_list,
                    )

                # ── Decision (LLM) ────────────────────────────────────────────
                _t1 = time.monotonic()
                try:
                    response = await resilient_completion(
                        primary=self._primary,
                        base_kwargs=self._build_llm_kwargs(memory.messages),
                        fallbacks=self.fallbacks,
                        timeout=120.0,
                        log=self._log,
                    )
                except Exception as e:
                    await self._log(f"LLM error after retries/fallbacks: {e}")
                    return CaseResult(
                        status="error", reason=f"LLM error: {e}",
                        steps=steps, screenshot_b64=last_screenshot_b64,
                        log="\n".join(log_lines),
                        step_logs=step_logs_list,
                    )

                _step_llm_ms = int((time.monotonic() - _t1) * 1000)

                # Extract token usage
                usage = getattr(response, "usage", None)
                if usage:
                    _step_tokens = (
                        getattr(usage, "prompt_tokens", 0) or 0,
                        getattr(usage, "completion_tokens", 0) or 0,
                        getattr(usage, "total_tokens", 0) or 0,
                    )
                    _case_total_tokens += _step_tokens[2]
                else:
                    _step_tokens = (0, 0, 0)

                msg = response.choices[0].message
                memory.messages.append(msg.model_dump(exclude_none=True))

                # Log LLM reasoning content whenever present (helps debugging)
                msg_content = (getattr(msg, "content", "") or "").strip()
                _step_thought = msg_content  # save for StepLog
                if msg_content:
                    await self._log(f"  💭 {msg_content[:400]}")
                    log_lines.append(f"[{steps}] LLM: {msg_content[:400]}")

                tool_calls = getattr(msg, "tool_calls", None) or []

                # Some models (notably GLM-4.5V) narrate the action in plain text
                # ("I'll tap the Discover tab", "scroll") instead of emitting a
                # structured tool call. Force one by re-running the SAME step with
                # tool_choice="required" before wasting a step on a nudge.
                if not tool_calls:
                    await self._log("  No structured tool call — retrying with tool_choice=required…")
                    memory.messages.pop()  # drop the narration-only turn
                    try:
                        forced_kwargs = self._build_llm_kwargs(memory.messages)
                        forced_kwargs["tool_choice"] = "required"
                        response = await resilient_completion(
                            primary=self._primary, base_kwargs=forced_kwargs,
                            fallbacks=self.fallbacks, timeout=120.0, log=self._log,
                        )
                        msg = response.choices[0].message
                        memory.messages.append(msg.model_dump(exclude_none=True))
                        forced_content = (getattr(msg, "content", "") or "").strip()
                        if forced_content:
                            _step_thought = forced_content
                            await self._log(f"  💭 {forced_content[:400]}")
                        tool_calls = getattr(msg, "tool_calls", None) or []
                    except Exception as e:
                        await self._log(f"  Forced tool call failed: {e}")

                if not tool_calls:
                    no_action_streak += 1
                    if not msg_content:
                        await self._log("No tool call, no content — nudging…")
                    else:
                        await self._log("No tool call — nudging…")
                    log_lines.append(f"[{steps}] LLM said (no action): {msg_content[:200]}")
                    # Drop the narration-only assistant turn so it doesn't snowball
                    # in history and reinforce the "describe instead of act" pattern.
                    if (memory.messages and memory.messages[-1].get("role") == "assistant"
                            and not memory.messages[-1].get("tool_calls")):
                        memory.messages.pop()
                    # Escalate: a stuck narration loop never fires action-level stuck
                    # detection (there are no actions), so guard it explicitly.
                    if no_action_streak == 3:
                        await self._log("  ⚠ 3 steps with no action — forcing 'back' to break the loop")
                        try:
                            await self.device.global_action("back")
                            await asyncio.sleep(1.0)
                        except Exception:
                            pass
                    if no_action_streak >= _MAX_NO_ACTION:
                        await self._log(
                            f"  🛑 {_MAX_NO_ACTION} steps with no tool call — aborting "
                            f"(model is narrating instead of acting)"
                        )
                        return CaseResult(
                            status="error",
                            reason=(f"Model produced no tool call for {_MAX_NO_ACTION} consecutive "
                                    f"steps — it described actions in text but never called a tool. "
                                    f"Try a model with stronger tool-calling (e.g. Claude)."),
                            steps=steps, screenshot_b64=last_screenshot_b64,
                            log="\n".join(log_lines), step_logs=step_logs_list,
                        )
                    # Nudge: force the LLM to call a tool on the next turn
                    memory.messages.append({
                        "role": "user",
                        "content": (
                            "You must call a tool to proceed — do NOT just describe the screen. "
                            "Review your goal and take the next concrete action using one of the "
                            "available tools. If the task is fully complete, call mark_done()."
                        ),
                    })
                    steps += 1
                    continue

                # A tool call was produced — reset the no-action guard.
                no_action_streak = 0

                # ── Action + Verification ─────────────────────────────────────
                _t2 = time.monotonic()
                done_result: Optional[CaseResult] = None
                tool_results = []

                for tc in tool_calls:
                    fn_name = tc.function.name
                    try:
                        args = json.loads(tc.function.arguments or "{}")
                    except json.JSONDecodeError:
                        args = {}

                    await self._log(f"  → {fn_name}({args})")
                    log_lines.append(f"[{steps}] {fn_name}({args})")

                    if fn_name == "remember":
                        if self.login_context:
                            args = self.login_context.redact(args)
                        result_text = memory.remember(args.get("key", ""), args.get("value", ""))
                        await self._log(f"    📝 {result_text}")
                        tool_results.append({
                            "tool_call_id": tc.id,
                            "role": "tool",
                            "name": fn_name,
                            "content": result_text,
                        })
                        continue

                    if fn_name == "request_screenshot":
                        if _screenshot_requests_used >= _MAX_SCREENSHOT_REQUESTS:
                            result_text = (
                                f"Rejected: already used {_screenshot_requests_used}/"
                                f"{_MAX_SCREENSHOT_REQUESTS} screenshot requests this case. "
                                "Trust the UI Elements list."
                            )
                            await self._log(f"    🚫 {result_text}")
                        elif need_screenshot:
                            # Current step already sent a screenshot — no need to flag next one
                            result_text = (
                                "No effect: current step already included a screenshot. "
                                "You already have visual context."
                            )
                            await self._log(f"    ⚠ {result_text}")
                        else:
                            _force_screenshot_next = True
                            _screenshot_requests_used += 1
                            result_text = (
                                f"OK: screenshot will be included next step "
                                f"({_screenshot_requests_used}/{_MAX_SCREENSHOT_REQUESTS} used)."
                            )
                            await self._log(f"    📸 {result_text}")
                        tool_results.append({
                            "tool_call_id": tc.id,
                            "role": "tool",
                            "name": fn_name,
                            "content": result_text,
                        })
                        continue

                    if fn_name == "mark_done":
                        status = args["status"]
                        reason = args.get("reason", "")
                        wait_secs = min(float(args.get("wait_before_verify", 0)), 5)
                        if wait_secs > 0:
                            await self._log(f"  ⏳ Waiting {wait_secs:.1f}s for animation/toast…")
                            await asyncio.sleep(wait_secs)
                            # Re-capture screenshot after waiting (toast should be visible now)
                            try:
                                fresh_bytes = await self.device.screenshot()
                                resized_fresh, _, _ = await asyncio.to_thread(_resize_screenshot, fresh_bytes)
                                _step_screenshot_b64 = base64.b64encode(resized_fresh).decode()
                                last_screenshot_b64 = base64.b64encode(fresh_bytes).decode()
                            except Exception:
                                pass
                        if status == "pass":
                            await self._log("  Verifying pass claim…")
                            confirmed, v_reason, v_b64, v_gap = await self._verifier.verify(
                                self.device, case.expected, self._log,
                                action_history=memory.action_history,
                                agent_reason=reason,
                                # Pass last post-action transient (closest to toast)
                                # instead of current step's (post-settle, toast gone)
                                pre_screenshot_b64=_last_action_screenshot_b64 or _step_screenshot_b64,
                            )
                            if v_b64:
                                last_screenshot_b64 = v_b64
                                # Use verifier's combined screenshot (pre+fresh) as
                                # this step's evidence in the replay — captures the
                                # post-action state which is critical for mark_done
                                # debugging.
                                _step_screenshot_b64 = v_b64
                            if confirmed:
                                await self._log(f"  ✓ Verified: {v_reason}")
                                log_lines.append(f"[{steps}] VERIFIED_PASS: {v_reason}")
                                done_result = CaseResult(
                                    status="pass",
                                    reason=f"{reason} [verified: {v_reason}]",
                                    steps=steps + 1,
                                    screenshot_b64=last_screenshot_b64,
                                    log="\n".join(log_lines),
                                    action_history=list(memory.action_records),
                                )
                                result_text = "Marked as pass (verified)"
                            else:
                                verify_fail_count += 1
                                await self._log(f"  ✗ Pass rejected — {v_reason}")
                                if v_gap:
                                    await self._log(f"  📋 Gap: {v_gap}")
                                log_lines.append(f"[{steps}] VERIFY_FAIL ({verify_fail_count}/{_MAX_VERIFY_FAILS}): {v_reason}")

                                # Circuit breaker: too many failed mark_done(pass) attempts
                                # means the agent is hallucinating or task is impossible
                                if verify_fail_count >= _MAX_VERIFY_FAILS:
                                    await self._log(
                                        f"  🛑 Circuit broken: {verify_fail_count} consecutive verify failures — "
                                        "agent appears to be hallucinating. Auto-failing."
                                    )
                                    return CaseResult(
                                        status="fail",
                                        reason=(
                                            f"Verification rejected {verify_fail_count} times in a row. "
                                            f"Last reason: {v_reason}"
                                        ),
                                        steps=steps + 1,
                                        screenshot_b64=last_screenshot_b64,
                                        log="\n".join(log_lines),
                                        action_history=list(memory.action_records),
                                        step_logs=step_logs_list,
                                    )

                                gap_hint = f" Gap: {v_gap}" if v_gap else ""
                                # Strong correction message — explicitly tell the agent
                                # not to repeat the same false claim, and consult fresh
                                # observation from THIS step's screenshot only.
                                result_text = (
                                    f"VERIFICATION REJECTED ({verify_fail_count}/{_MAX_VERIFY_FAILS}): {v_reason}.{gap_hint}\n\n"
                                    "IMPORTANT:\n"
                                    "- Do NOT repeat the same mark_done claim. Your previous reason "
                                    "did not match what's actually on screen.\n"
                                    "- Re-read the CURRENT screenshot and [UI Elements] carefully — "
                                    "ignore numbers from your past messages or memory.\n"
                                    "- Possible reasons: (a) the action had no effect (UI may be "
                                    "blocked, e.g. game debuff), (b) you misread the screen, "
                                    "(c) you need a different action.\n"
                                    "- If the expected result is genuinely not achievable, call "
                                    "mark_done(status='fail') honestly instead of repeating false claims."
                                )
                        else:
                            done_result = CaseResult(
                                status=status,
                                reason=reason,
                                steps=steps + 1,
                                screenshot_b64=last_screenshot_b64,
                                log="\n".join(log_lines),
                                action_history=list(memory.action_records),
                            )
                            result_text = f"Marked as {status}"
                    else:
                        try:
                            result_text = await self._dispatch(fn_name, args)
                        except (ValueError, KeyError) as e:
                            # Transient error (e.g. stale element index after screen
                            # transition) — re-fetch UI tree and retry once.
                            if fn_name == "tap_element":
                                await self._log(f"    ⟳ {fn_name} failed ({e}), refreshing UI and retrying…")
                                await asyncio.sleep(1.0)
                                try:
                                    ui_text, _ui_elements = await self.device.get_ui_state()
                                    result_text = await self._dispatch(fn_name, args)
                                except Exception as e2:
                                    result_text = f"ERROR (after retry): {e2}"
                                    await self._log(f"  ✗ Retry also failed: {e2}")
                                    log_lines.append(f"[{steps}] TOOL_ERROR_RETRY: {e2}")
                            else:
                                result_text = f"ERROR: {e}"
                        except Exception as e:
                            result_text = f"ERROR: {e}"
                            await self._log(f"  ✗ Tool error: {e}")
                            log_lines.append(f"[{steps}] TOOL_ERROR: {e}")

                        if not result_text.startswith("ERROR"):
                            await self._log(f"    ↳ {result_text}")
                        memory.record_action(steps, fn_name, args, result_text)

                        # Capture one transient screenshot shortly after tap to
                        # preserve short-lived UI (toasts, floating +N, flash).
                        # Single fixed timing is more reliable than burst — the
                        # "largest sample" heuristic could pick mid-transition
                        # frames that confuse the next step's perception.
                        if fn_name in ("tap_element", "tap") and not result_text.startswith("ERROR"):
                            try:
                                await asyncio.sleep(0.35)  # toast window sweet spot
                                transient_bytes = await self.device.screenshot()
                                resized_t, _, _ = await asyncio.to_thread(_resize_screenshot, transient_bytes)
                                if _ui_elements:
                                    annotated_t = await asyncio.to_thread(
                                        _annotate_screenshot,
                                        resized_t, _ui_elements,
                                        self.device.screen_width, self.device.screen_height,
                                    )
                                    _step_screenshot_b64 = base64.b64encode(annotated_t).decode()
                                else:
                                    _step_screenshot_b64 = base64.b64encode(resized_t).decode()
                                last_screenshot_b64 = base64.b64encode(transient_bytes).decode()
                                _last_action_screenshot_b64 = base64.b64encode(resized_t).decode()
                            except Exception:
                                pass

                    tool_results.append({
                        "tool_call_id": tc.id,
                        "role": "tool",
                        "name": fn_name,
                        "content": result_text,
                    })

                memory.messages.extend(tool_results)

                # ── Record step for replay ─────────────────────────────────────
                _step_action_ms = int((time.monotonic() - _t2) * 1000)
                # Record StepLog for ANY step with tool calls — including
                # mark_done (even rejected), remember, request_screenshot.
                # Previously we only recorded steps with device actions, which
                # left mark_done attempts invisible in the replay.
                if tool_calls:
                    action_parts = [
                        f"{tc.function.name}({_readable_args(tc.function.arguments)})"
                        for tc in tool_calls
                    ]
                    result_parts = [
                        tr["content"] for tr in tool_results
                    ]
                    step_logs_list.append(StepLog(
                        step=steps + 1,
                        thought=_step_thought[:800],
                        action=" | ".join(action_parts),
                        action_result=" | ".join(result_parts),
                        screenshot_b64=_step_screenshot_b64,
                        prompt_tokens=_step_tokens[0],
                        completion_tokens=_step_tokens[1],
                        total_tokens=_step_tokens[2],
                        perception_ms=_step_perception_ms,
                        llm_ms=_step_llm_ms,
                        action_ms=_step_action_ms,
                    ))

                if done_result is not None:
                    done_result.step_logs = step_logs_list
                    done_result.total_tokens = _case_total_tokens
                    await self._log(f"✓ Done: {done_result.status} — {done_result.reason} (tokens: {_case_total_tokens})")
                    return done_result

                memory.prev_ui_text = ui_text
                steps += 1
                delay = _settle_delay([tc.function.name for tc in tool_calls], self.step_delay)
                if delay:
                    await asyncio.sleep(delay)

        except Exception as e:
            await self._log(f"Unexpected error: {e}")
            return CaseResult(
                status="error", reason=str(e), steps=steps,
                screenshot_b64=last_screenshot_b64,
                log="\n".join(log_lines),
                action_history=list(memory.action_records),
                step_logs=step_logs_list,
            )

        await self._log(f"Max steps ({self.max_steps}) reached without completion")
        return CaseResult(
            status="fail",
            reason=f"Exceeded {self.max_steps} steps without completing the test",
            steps=steps,
            screenshot_b64=last_screenshot_b64,
            log="\n".join(log_lines),
            action_history=list(memory.action_records),
            step_logs=step_logs_list,
        )
