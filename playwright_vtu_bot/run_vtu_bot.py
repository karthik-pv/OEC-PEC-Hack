from __future__ import annotations

import re
import sys
import time
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Browser, Frame, Page, sync_playwright

TARGET_URL = "https://online.vtu.ac.in/student/learning/1-municipal-solid-waste-management"
TARGET_PLAYBACK_RATE = 2.0
POLL_INTERVAL_SECONDS = 1.2
PLAY_COOLDOWN_SECONDS = 5.0
PLAYBACK_RATE_APPLY_COOLDOWN_SECONDS = 5.0
FORCED_UNPAUSE_COOLDOWN_SECONDS = 1.4
REBIND_DELAY_AFTER_NAV_SECONDS = 1.1
NAVIGATION_SETTLE_SECONDS = 1.1
KICKSTART_TRIES = 7
KICKSTART_DELAY_SECONDS = 0.65
MANUAL_SWITCH_CONFIRM_POLLS = 2
STUCK_PAUSED_TICKS_FOR_RECOVERY = 8
STUCK_RECOVERY_COOLDOWN_SECONDS = 8.0
BLACK_PLAYER_SOFT_RECOVERY_TICKS = 8
BLACK_PLAYER_HARD_RECOVERY_TICKS = 30
BLACK_PLAYER_RECOVERY_COOLDOWN_SECONDS = 8.0
POST_NAV_START_TRIES = 5
POST_NAV_RATE_SETTLE_SECONDS = 1.0
POST_NAV_VERIFY_TIMEOUT_SECONDS = 2.4


class VtuPlaywrightBot:
	def __init__(self, page: Page) -> None:
		self.page = page
		self.active_frame: Optional[Frame] = None
		self.current_video_key: Optional[str] = None
		self.last_ended_video_key: Optional[str] = None
		self.last_play_attempt_at: float = 0.0
		self.rebind_not_before: float = 0.0
		self.navigation_in_progress: bool = False
		self.last_status_log_at: float = 0.0
		self.missing_video_ticks: int = 0
		self.last_black_recovery_at: float = 0.0
		self.last_rate_apply_at: float = 0.0
		self.last_known_lecture_key: Optional[str] = None
		self.last_known_lecture_label: Optional[str] = None
		self.pending_switch_key: Optional[str] = None
		self.pending_switch_label: Optional[str] = None
		self.pending_switch_polls: int = 0
		self.last_observed_time: float = -1.0
		self.stuck_paused_ticks: int = 0
		self.last_stuck_recovery_at: float = 0.0
		self.last_forced_unpause_at: float = 0.0

	def _log(self, message: str) -> None:
		print(f"[VTU Playwright Bot] {message}", flush=True)

	@staticmethod
	def _is_youtube_url(url: str) -> bool:
		text = (url or "").lower()
		return "youtube" in text or "youtu.be" in text

	def _frame_metrics(self, frame: Frame) -> Optional[Dict[str, Any]]:
		try:
			element = frame.frame_element()
			if not element:
				return None

			metrics = element.evaluate(
				"""el => {
					const rect = el.getBoundingClientRect();
					const style = window.getComputedStyle(el);
					const centerX = Math.min(window.innerWidth - 1, Math.max(0, rect.left + rect.width / 2));
					const centerY = Math.min(window.innerHeight - 1, Math.max(0, rect.top + rect.height / 2));
					const topEl = document.elementFromPoint(centerX, centerY);
					const visible =
						style.display !== "none" &&
						style.visibility !== "hidden" &&
						Number(style.opacity) !== 0 &&
						rect.width > 150 &&
						rect.height > 80 &&
						rect.bottom > 0 &&
						rect.right > 0 &&
						rect.top < window.innerHeight &&
						rect.left < window.innerWidth;

					return {
						visible,
						topmost: topEl === el,
						area: Math.max(0, rect.width * rect.height)
					};
				}"""
			)

			if not metrics:
				return None

			return {
				"visible": bool(metrics.get("visible")),
				"topmost": bool(metrics.get("topmost")),
				"area": float(metrics.get("area") or 0.0),
			}
		except PlaywrightError:
			return None

	def _find_best_youtube_frame(self) -> Optional[Frame]:
		visible: list[tuple[float, Frame]] = []
		fallback: list[Frame] = []

		for frame in self.page.frames:
			if frame == self.page.main_frame:
				continue

			if not self._is_youtube_url(frame.url):
				continue

			fallback.append(frame)
			metrics = self._frame_metrics(frame)
			if metrics and metrics["visible"]:
				score = metrics["area"]
				if metrics.get("topmost"):
					score += 1_000_000_000

				state = self._read_video_state(frame)
				if state:
					score += 50_000_000
					if state["duration"] > 0:
						score += 25_000_000
					if not state["paused"]:
						score += 10_000_000
					score += min(state["currentTime"], 3600)

				visible.append((score, frame))

		if visible:
			visible.sort(key=lambda item: item[0], reverse=True)
			return visible[0][1]

		if fallback:
			return fallback[0]

		return None

	def _frame_is_usable(self, frame: Frame) -> bool:
		try:
			if frame.is_detached():
				return False
		except Exception:
			pass

		if not self._is_youtube_url(frame.url):
			return False

		metrics = self._frame_metrics(frame)
		if metrics and metrics["visible"]:
			return True

		try:
			return bool(frame.evaluate("() => !!document.querySelector('video')"))
		except PlaywrightError:
			return False

	def _ensure_active_frame(self) -> Optional[Frame]:
		if self.active_frame and self._frame_is_usable(self.active_frame):
			return self.active_frame

		self.active_frame = None
		if time.time() < self.rebind_not_before:
			return None

		candidate = self._find_best_youtube_frame()
		if not candidate:
			return None

		self.active_frame = candidate
		return self.active_frame

	@staticmethod
	def _video_key_from_url(url: str) -> Optional[str]:
		if not url:
			return None

		try:
			parsed = urlparse(url)
			query = parse_qs(parsed.query)
			if query.get("v"):
				return query["v"][0]

			match = re.search(r"/embed/([^/?#]+)", parsed.path or "")
			if match:
				return match.group(1)

			return url.split("#")[0]
		except Exception:
			return url

	def _video_key_from_frame(self, frame: Frame) -> Optional[str]:
		return self._video_key_from_url(frame.url)

	def _read_video_state(self, frame: Frame) -> Optional[Dict[str, float]]:
		try:
			result = frame.evaluate(
				"""() => {
					const video = document.querySelector("video");
					if (!video) {
						return null;
					}

					return {
						paused: Boolean(video.paused),
						ended: Boolean(video.ended),
						currentTime: Number(video.currentTime || 0),
						duration: Number(video.duration || 0),
						readyState: Number(video.readyState || 0),
						playbackRate: Number(video.playbackRate || 1)
					};
				}"""
			)
			if not result:
				return None
			return {
				"paused": bool(result.get("paused")),
				"ended": bool(result.get("ended")),
				"currentTime": float(result.get("currentTime") or 0.0),
				"duration": float(result.get("duration") or 0.0),
				"readyState": float(result.get("readyState") or 0.0),
				"playbackRate": float(result.get("playbackRate") or 1.0),
			}
		except PlaywrightError:
			return None

	def _apply_playback_rate(self, frame: Frame, force: bool = False) -> bool:
		now = time.time()
		if not force and now - self.last_rate_apply_at < PLAYBACK_RATE_APPLY_COOLDOWN_SECONDS:
			return False

		try:
			result = frame.evaluate(
				r"""(rate) => {
					const video = document.querySelector("video");
					if (!video) {
						return null;
					}

					const before = Number(video.playbackRate || 1);
					video.playbackRate = Number(rate || 1);
					const after = Number(video.playbackRate || 1);

					return { before, after };
				}""",
				float(TARGET_PLAYBACK_RATE),
			)
		except PlaywrightError:
			return False

		self.last_rate_apply_at = now
		if not result:
			return False

		before = float(result.get("before") or 0.0)
		after = float(result.get("after") or 0.0)
		if abs(before - after) > 0.01 or force:
			self._log(f"Playback rate set to {after:.2f}x.")

		return True

	def _request_play(self, reason: str, force: bool = False) -> bool:
		now = time.time()
		if not force and now - self.last_play_attempt_at < PLAY_COOLDOWN_SECONDS:
			return False

		frame = self._ensure_active_frame()
		if not frame:
			return False

		attempted = False
		selectors = [
			"button.ytp-large-play-button",
			"button.ytp-play-button[aria-label*='Play']",
			"button.ytp-play-button[title*='Play']",
		]

		for selector in selectors:
			button = frame.locator(selector).first
			try:
				if button.is_visible(timeout=250):
					button.click(timeout=700)
					attempted = True
					break
			except PlaywrightError:
				continue

		if not attempted:
			video = frame.locator("video").first
			try:
				if video.is_visible(timeout=250):
					video.click(timeout=700)
					attempted = True
			except PlaywrightError:
				pass

		if not attempted:
			try:
				frame.focus("body", timeout=500)
				self.page.keyboard.press("k")
				attempted = True
			except PlaywrightError:
				pass

		if attempted:
			self.last_play_attempt_at = now
			self._log(f"Play requested ({reason}).")

		return attempted

	def _force_unpause(self, frame: Frame, reason: str, force: bool = False) -> bool:
		now = time.time()
		if not force and now - self.last_forced_unpause_at < FORCED_UNPAUSE_COOLDOWN_SECONDS:
			return False

		self.last_forced_unpause_at = now
		result: Optional[Dict[str, Any]] = None
		try:
			result = frame.evaluate(
				r"""async () => {
					const video = document.querySelector("video");
					if (!video) {
						return { hasVideo: false, paused: true, path: "no-video" };
					}

					const clickElement = (el) => {
						if (!el) return false;
						try {
							el.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true, composed: true }));
							el.dispatchEvent(new MouseEvent("mouseup", { bubbles: true, cancelable: true, composed: true }));
							el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, composed: true }));
							return true;
						} catch {
							return false;
						}
					};

					const tryPlay = async () => {
						try {
							await video.play();
							return true;
						} catch {
							return false;
						}
					};

					let path = "";

					if (!video.paused) {
						return {
							hasVideo: true,
							paused: false,
							path: "already-playing",
							currentTime: Number(video.currentTime || 0),
						};
					}

					const button = document.querySelector("button.ytp-play-button") || document.querySelector("button.ytp-large-play-button");
					if (button && clickElement(button)) {
						path = "button-click";
					}
					if (!video.paused && path) {
						return {
							hasVideo: true,
							paused: false,
							path,
							currentTime: Number(video.currentTime || 0),
						};
					}

					if (await tryPlay()) {
						path = path ? `${path}|play` : "play";
					}
					if (!video.paused) {
						return {
							hasVideo: true,
							paused: false,
							path,
							currentTime: Number(video.currentTime || 0),
						};
					}

					video.muted = true;
					if (await tryPlay()) {
						path = path ? `${path}|muted-play` : "muted-play";
					}
					if (!video.paused) {
						return {
							hasVideo: true,
							paused: false,
							path,
							currentTime: Number(video.currentTime || 0),
						};
					}

					clickElement(video);
					const player = document.querySelector(".html5-video-player") || document.querySelector("#movie_player");
					clickElement(player);
					path = path ? `${path}|video-click` : "video-click";

					try {
						document.dispatchEvent(new KeyboardEvent("keydown", { key: "k", code: "KeyK", bubbles: true }));
						document.dispatchEvent(new KeyboardEvent("keyup", { key: "k", code: "KeyK", bubbles: true }));
						path = `${path}|kbd-k`;
					} catch {}

					try {
						video.currentTime = Math.max(0, Number(video.currentTime || 0)) + 0.01;
						await tryPlay();
						path = `${path}|seek-play`;
					} catch {}

					return {
						hasVideo: true,
						paused: Boolean(video.paused),
						path,
						currentTime: Number(video.currentTime || 0),
					};
				}"""
			)
		except PlaywrightError:
			return False

		if not result or not result.get("hasVideo"):
			return False

		paused = bool(result.get("paused"))
		if not paused:
			path = str(result.get("path") or "forced-unpause")
			current_time = float(result.get("currentTime") or 0.0)
			self._log(f"Playback resumed ({reason}) via {path} at t={current_time:.1f}s.")
			return True

		return False

	def _frame_debug_summary(self, frame: Frame) -> Optional[Dict[str, Any]]:
		try:
			result = frame.evaluate(
				r"""() => {
					const text = (document.body?.innerText || "").replace(/\s+/g, " ").trim();
					return {
						readyState: document.readyState || "",
						title: document.title || "",
						bodyText: text.slice(0, 180)
					};
				}"""
			)
			if not result:
				return None
			return {
				"readyState": str(result.get("readyState") or ""),
				"title": str(result.get("title") or ""),
				"bodyText": str(result.get("bodyText") or ""),
			}
		except PlaywrightError:
			return None

	def _reclick_current_lecture(self) -> bool:
		try:
			return bool(
				self.page.evaluate(
					r"""() => {
						const norm = (value) => String(value || "").replace(/\s+/g, " ").trim();
						const rows = Array.from(document.querySelectorAll("div.cursor-pointer")).filter((row) => {
							return /\b(?:lec(?:ture)?)\s*\d+\b/i.test(norm(row.textContent));
						});
						const current = rows.find((row) => {
							const text = norm(row.textContent);
							if (/\bPlaying\b/i.test(text)) {
								return true;
							}
							const className = row.className || "";
							return className.includes("bg-primary/10") || className.includes("border-primary/30");
						});

						if (!current) {
							return false;
						}

						try {
							current.scrollIntoView({ behavior: "auto", block: "center" });
						} catch {}

						try {
							current.click();
							return true;
						} catch {
							return false;
						}
					}"""
				)
			)
		except PlaywrightError:
			return False

	def _recover_black_player(self, frame: Frame) -> None:
		now = time.time()
		if now - self.last_black_recovery_at < BLACK_PLAYER_RECOVERY_COOLDOWN_SECONDS:
			return

		debug = self._frame_debug_summary(frame)
		if debug:
			self._log(
				"Black-player recovery details: "
				f"readyState={debug['readyState']} title={debug['title']!r} text={debug['bodyText']!r}"
			)

		reclicked = self._reclick_current_lecture()
		self.active_frame = None
		self.last_play_attempt_at = 0.0
		self.rebind_not_before = time.time() + 0.8
		self.last_black_recovery_at = now
		self._log(
			"Black-player recovery triggered "
			f"(missingVideoTicks={self.missing_video_ticks}, reclickedLecture={reclicked})."
		)
		self._request_play("black-player-recovery", force=True)

	def _read_current_lecture_state(self) -> Optional[Dict[str, str]]:
		try:
			result = self.page.evaluate(
				r"""() => {
					const norm = (value) => String(value || "").replace(/\s+/g, " ").trim();
					const rows = Array.from(document.querySelectorAll("div.cursor-pointer")).filter((row) => {
						return /\b(?:lec(?:ture)?)\s*\d+\b/i.test(norm(row.textContent));
					});
					const current = rows.find((row) => {
						const text = norm(row.textContent);
						if (/\bPlaying\b/i.test(text)) {
							return true;
						}
						const className = row.className || "";
						return className.includes("bg-primary/10") || className.includes("border-primary/30");
					});
					if (!current) {
						return null;
					}

					const fullText = norm(current.textContent);
					const stableText = norm(
						fullText
							.replace(/\bplaying\b/gi, "")
							.replace(/\bcompleted\b/gi, "")
							.replace(/\bin\s*progress\b/gi, "")
							.replace(/\d{1,3}%/g, "")
							.replace(/\b\d{1,2}:\d{2}(?::\d{2})?\b/g, "")
					);

					const keyMatch = stableText.match(/\b(?:lec(?:ture)?)\s*\d+\b[^|]*/i);
					const key = norm((keyMatch ? keyMatch[0] : stableText).slice(0, 140)).toLowerCase();

					return {
						key,
						label: stableText.slice(0, 180)
					};
				}"""
			)
			if not result:
				return None
			key = str(result.get("key") or "").strip()
			label = str(result.get("label") or "").strip()
			if not key:
				return None
			return {
				"key": key,
				"label": label,
			}
		except PlaywrightError:
			return None

	def _click_lecture_by_key(self, lecture_key: str) -> bool:
		target = (lecture_key or "").strip().lower()
		if not target:
			return False

		try:
			return bool(
				self.page.evaluate(
					r"""(targetKey) => {
						const norm = (value) => String(value || "").replace(/\s+/g, " ").trim();
						const lectureKeyFromText = (text) => {
							const normalized = norm(text);
							const cleaned = norm(
								normalized
									.replace(/\bplaying\b/gi, "")
									.replace(/\bcompleted\b/gi, "")
									.replace(/\bin\s*progress\b/gi, "")
									.replace(/\d{1,3}%/g, "")
									.replace(/\b\d{1,2}:\d{2}(?::\d{2})?\b/g, "")
							);
							const match = cleaned.match(/\b(?:lec(?:ture)?)\s*\d+\b[^|]*/i);
							return norm((match ? match[0] : cleaned).slice(0, 140)).toLowerCase();
						};

						const rows = Array.from(document.querySelectorAll("div.cursor-pointer")).filter((row) => {
							return /\b(?:lec(?:ture)?)\s*\d+\b/i.test(norm(row.textContent));
						});

						const row = rows.find((item) => lectureKeyFromText(item.textContent) === targetKey);
						if (!row) {
							return false;
						}

						try {
							row.scrollIntoView({ behavior: "auto", block: "center" });
						} catch {}

						try {
							row.click();
							return true;
						} catch {
							return false;
						}
					}""",
					target,
				)
			)
		except PlaywrightError:
			return False

	def _post_navigation_start(self, lecture_key: str, previous_video_key: str) -> None:
		target = (lecture_key or "").strip().lower()
		previous_key = (previous_video_key or "").strip().lower()
		self._log("Post-navigation: attempting playback handoff to next lecture.")

		if target:
			selected = False
			for _ in range(3):
				selected = self._click_lecture_by_key(target)
				if selected:
					break
				time.sleep(0.2)
			if selected:
				self._log("Post-navigation: re-selected target lecture row.")

		self.active_frame = None
		self.current_video_key = None
		self.last_play_attempt_at = 0.0
		self.last_forced_unpause_at = 0.0
		self.last_rate_apply_at = 0.0
		self.rebind_not_before = time.time() + 0.3

		for attempt in range(1, POST_NAV_START_TRIES + 1):
			frame = self._ensure_active_frame()
			if not frame:
				time.sleep(0.35)
				continue

			self._apply_playback_rate(frame, force=True)
			
			# Wait a bit after setting rate to let it settle
			time.sleep(3.0) 
			
			state = self._read_video_state(frame)
			if state and state.get("paused"):
				self._log("Video is paused after navigation. Executing kickstart.")
				self.kickstart_playback()

			self._force_unpause(frame, f"post-navigation-attempt-{attempt}", force=True)
			self._request_play(f"post-navigation-attempt-{attempt}", force=True)

			state = self._read_video_state(frame)
			frame_key = (self._video_key_from_frame(frame) or "").strip().lower()
			if state:
				paused = bool(state.get("paused"))
				ended = bool(state.get("ended"))
				current_time = float(state.get("currentTime") or 0.0)
				duration = float(state.get("duration") or 0.0)
				near_end = duration > 0 and current_time >= (duration - 0.4)
				same_as_previous = bool(previous_key and frame_key and frame_key == previous_key)

				if not paused and not ended and not near_end and not same_as_previous:
					self._log(
						f"Post-navigation start confirmed on attempt {attempt} "
						f"at t={current_time:.1f}s videoKey={frame_key or 'unknown'}."
					)
					return

			self._log(
				f"Post-navigation attempt {attempt}: still not playing after rate settle; running kickstart."
			)
			self.kickstart_playback()

			verify_deadline = time.time() + POST_NAV_VERIFY_TIMEOUT_SECONDS
			while time.time() < verify_deadline:
				verify_frame = self._ensure_active_frame()
				if not verify_frame:
					time.sleep(0.2)
					continue

				verify_state = self._read_video_state(verify_frame)
				verify_key = (self._video_key_from_frame(verify_frame) or "").strip().lower()
				if verify_state:
					verify_paused = bool(verify_state.get("paused"))
					verify_ended = bool(verify_state.get("ended"))
					verify_current = float(verify_state.get("currentTime") or 0.0)
					verify_duration = float(verify_state.get("duration") or 0.0)
					verify_near_end = verify_duration > 0 and verify_current >= (verify_duration - 0.4)
					verify_same_as_previous = bool(previous_key and verify_key and verify_key == previous_key)

					if not verify_paused and not verify_ended and not verify_near_end and not verify_same_as_previous:
						self._log(
							f"Post-navigation start confirmed after kickstart on attempt {attempt} "
							f"at t={verify_current:.1f}s videoKey={verify_key or 'unknown'}."
						)
						return

				self._force_unpause(verify_frame, f"post-navigation-verify-{attempt}", force=True)
				self._request_play(f"post-navigation-verify-{attempt}", force=True)
				time.sleep(0.25)

			time.sleep(0.45)

		self._log("Post-navigation start fallback: running kickstart sequence.")
		self.kickstart_playback()

	def _sync_manual_lecture_switch(self) -> None:
		lecture_state = self._read_current_lecture_state()
		if not lecture_state:
			return

		key = lecture_state["key"]
		label = lecture_state["label"]

		if self.last_known_lecture_key is None:
			self.last_known_lecture_key = key
			self.last_known_lecture_label = label
			self.pending_switch_key = None
			self.pending_switch_label = None
			self.pending_switch_polls = 0
			return

		if key == self.last_known_lecture_key:
			self.last_known_lecture_label = label
			self.pending_switch_key = None
			self.pending_switch_label = None
			self.pending_switch_polls = 0
			return

		if key != self.pending_switch_key:
			self.pending_switch_key = key
			self.pending_switch_label = label
			self.pending_switch_polls = 1
			return

		self.pending_switch_polls += 1
		if self.pending_switch_polls < MANUAL_SWITCH_CONFIRM_POLLS:
			return

		old_label = self.last_known_lecture_label or self.last_known_lecture_key or "unknown"
		self.last_known_lecture_key = key
		self.last_known_lecture_label = label
		self.pending_switch_key = None
		self.pending_switch_label = None
		self.pending_switch_polls = 0
		self._log(f"Lecture selection changed: {old_label!r} -> {label!r}")

		# Manual lecture switches should immediately reset stale frame/video bindings.
		self.active_frame = None
		self.current_video_key = None
		self.last_ended_video_key = None
		self.last_play_attempt_at = 0.0
		self.missing_video_ticks = 0
		self.stuck_paused_ticks = 0
		self.last_observed_time = -1.0
		self.rebind_not_before = time.time() + 0.35
		self.kickstart_playback()

	def kickstart_playback(self) -> None:
		self._log("Kickstart sequence: trying to start current lecture playback.")

		reclicked = self._reclick_current_lecture()
		if reclicked:
			self._log("Kickstart: re-clicked current lecture row.")
			self.active_frame = None
			self.rebind_not_before = time.time() + 0.4

		for attempt in range(1, KICKSTART_TRIES + 1):
			frame = self._ensure_active_frame()
			if not frame:
				time.sleep(KICKSTART_DELAY_SECONDS)
				continue

			self._apply_playback_rate(frame, force=True)

			self.last_play_attempt_at = 0.0
			self._request_play(f"kickstart-attempt-{attempt}", force=True)

			try:
				element = frame.frame_element()
				if element:
					element.scroll_into_view_if_needed(timeout=700)
					box = element.bounding_box()
					if box and box.get("width", 0) > 20 and box.get("height", 0) > 20:
						self.page.mouse.click(
							box["x"] + (box["width"] / 2),
							box["y"] + (box["height"] / 2),
						)
			except PlaywrightError:
				pass

			try:
				frame.focus("body", timeout=400)
				self.page.keyboard.press("k")
			except PlaywrightError:
				pass

			result: Optional[Dict[str, Any]] = None
			try:
				result = frame.evaluate(
					r"""async () => {
						const v = document.querySelector("video");
						if (!v) {
							return { hasVideo: false };
						}

						let played = false;
						let err = "";

						try {
							await v.play();
							played = true;
						} catch (e) {
							err = String(e && e.name ? `${e.name}: ${e.message || ""}` : e);
							try {
								v.muted = true;
								await v.play();
								played = true;
							} catch (e2) {
								const text = String(e2 && e2.name ? `${e2.name}: ${e2.message || ""}` : e2);
								err = err ? `${err} | ${text}` : text;
							}
						}

						return {
							hasVideo: true,
							played,
							paused: Boolean(v.paused),
							currentTime: Number(v.currentTime || 0),
							muted: Boolean(v.muted),
							err
						};
					}"""
				)
			except PlaywrightError:
				result = None

			if result and result.get("hasVideo") and not result.get("paused"):
				self._log(
					f"Kickstart success on attempt {attempt} "
					f"(t={float(result.get('currentTime') or 0):.1f}s, muted={bool(result.get('muted'))})."
				)
				return

			if attempt in (1, KICKSTART_TRIES):
				state_text = " no-video-element"
				if result and result.get("hasVideo"):
					state_text = (
						f" paused={bool(result.get('paused'))}"
						f" played={bool(result.get('played'))}"
						f" err={str(result.get('err') or '')!r}"
					)
				self._log(f"Kickstart attempt {attempt}/{KICKSTART_TRIES}:{state_text}")

			time.sleep(KICKSTART_DELAY_SECONDS)

		self._log("Kickstart ended; entering monitor loop.")

	def _click_next_lecture_or_module(self) -> Dict[str, Any]:
		preferred_lecture_key = (self.last_known_lecture_key or "").strip().lower()
		return self.page.evaluate(
			r"""async ({ preferredLectureKey }) => {
				const norm = (value) => String(value || "").replace(/\s+/g, " ").trim();
				const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

				const lectureKeyFromText = (text) => {
					const normalized = norm(text);
					const cleaned = norm(
						normalized
							.replace(/\bplaying\b/gi, "")
							.replace(/\bcompleted\b/gi, "")
							.replace(/\bin\s*progress\b/gi, "")
							.replace(/\d{1,3}%/g, "")
							.replace(/\b\d{1,2}:\d{2}(?::\d{2})?\b/g, "")
					);
					const match = cleaned.match(/\b(?:lec(?:ture)?)\s*\d+\b[^|]*/i);
					return norm((match ? match[0] : cleaned).slice(0, 140)).toLowerCase();
				};

				const isLectureRow = (row) => {
					if (!row) return false;
					return /\b(?:lec(?:ture)?)\s*\d+\b/i.test(norm(row.textContent));
				};

				const click = (el) => {
					if (!el) return false;
					try {
						el.scrollIntoView({ behavior: "auto", block: "center" });
					} catch {}
					try {
						el.click();
						return true;
					} catch {
						return false;
					}
				};

				const isModuleCard = (el) => {
					if (!el || !(el instanceof HTMLElement)) return false;
					const button = el.querySelector("button[aria-expanded]");
					if (!button) return false;
					const text = norm(el.textContent).toLowerCase();
					return /\d+\s*lectures?/.test(text);
				};

				const getRows = (moduleCard) => {
					if (!moduleCard) return [];
					return Array.from(moduleCard.querySelectorAll("div.cursor-pointer")).filter(isLectureRow);
				};

				const getToggle = (moduleCard) => {
					if (!moduleCard) return null;
					return moduleCard.querySelector("button[aria-expanded]");
				};

				const isOpen = (moduleCard) => {
					if (!moduleCard) return false;
					const button = getToggle(moduleCard);
					const expanded = button && button.getAttribute("aria-expanded") === "true";
					const openState = moduleCard.getAttribute("data-state") === "open";
					return Boolean(expanded || openState);
				};

				const getCurrentLectureIndex = (rows) => {
					if (!rows.length) return -1;
					let idx = rows.findIndex((row) => /\bPlaying\b/i.test(norm(row.textContent)));
					if (idx !== -1) return idx;
					idx = rows.findIndex((row) => {
						const className = row.className || "";
						return className.includes("bg-primary/10") || className.includes("border-primary/30");
					});
					return idx;
				};

				const getLectureIndexByKey = (rows, key) => {
					if (!rows.length || !key) return -1;
					return rows.findIndex((row) => lectureKeyFromText(row.textContent) === key);
				};

				const waitForRows = async (moduleCard, timeoutMs) => {
					const timeout = typeof timeoutMs === "number" ? timeoutMs : 2200;
					const start = Date.now();
					let rows = getRows(moduleCard);
					while (!rows.length && Date.now() - start < timeout) {
						await wait(120);
						rows = getRows(moduleCard);
					}
					return rows;
				};

				const cards = Array.from(document.querySelectorAll("div[data-state][data-orientation='vertical']")).filter(isModuleCard);
				if (!cards.length) {
					return { ok: false, action: "none", reason: "no-modules" };
				}

				let currentModuleIndex = -1;
				let currentLectureIndex = -1;

				if (preferredLectureKey) {
					for (let moduleIndex = 0; moduleIndex < cards.length; moduleIndex++) {
						const rows = getRows(cards[moduleIndex]);
						const matchIndex = getLectureIndexByKey(rows, preferredLectureKey);
						if (matchIndex !== -1) {
							currentModuleIndex = moduleIndex;
							currentLectureIndex = matchIndex;
							break;
						}
					}
				}

				if (currentModuleIndex === -1) {
					currentModuleIndex = cards.findIndex((card) => getCurrentLectureIndex(getRows(card)) !== -1);
				}
				if (currentModuleIndex === -1) {
					currentModuleIndex = cards.findIndex(isOpen);
				}
				if (currentModuleIndex === -1) {
					currentModuleIndex = 0;
				}

				const currentRows = getRows(cards[currentModuleIndex]);
				if (currentLectureIndex === -1 && preferredLectureKey) {
					currentLectureIndex = getLectureIndexByKey(currentRows, preferredLectureKey);
				}
				if (currentLectureIndex === -1) {
					currentLectureIndex = getCurrentLectureIndex(currentRows);
				}

				if (currentLectureIndex >= 0 && currentLectureIndex + 1 < currentRows.length) {
					const target = currentRows[currentLectureIndex + 1];
					const clicked = click(target);
					return {
						ok: clicked,
						action: "next-lecture",
						reason: clicked ? "clicked" : "click-failed",
						lectureKey: lectureKeyFromText(target?.textContent || "")
					};
				}

				for (let nextModuleIndex = currentModuleIndex + 1; nextModuleIndex < cards.length; nextModuleIndex++) {
					const nextModule = cards[nextModuleIndex];
					const wasOpen = isOpen(nextModule);
					if (!wasOpen) {
						const toggled = click(getToggle(nextModule));
						if (toggled) {
							await wait(220);
						}
					}

					const nextRows = await waitForRows(nextModule, wasOpen ? 500 : 2600);
					if (!nextRows.length) {
						continue;
					}

					const firstLecture = nextRows[0];
					const clicked = click(firstLecture);
					return {
						ok: clicked,
						action: "next-module-first-lecture",
						reason: clicked ? "clicked" : "click-failed",
						moduleIndex: nextModuleIndex,
						lectureKey: lectureKeyFromText(firstLecture?.textContent || "")
					};
				}

				return { ok: false, action: "none", reason: "course-complete" };
			}""",
			{"preferredLectureKey": preferred_lecture_key},
		)

	def _handle_video_ended(self) -> None:
		if self.navigation_in_progress:
			return

		self.navigation_in_progress = True
		try:
			self._log("Video ended. Trying to move to next lecture/section...")
			ended_video_key = (self.current_video_key or self.last_ended_video_key or "").strip().lower()
			max_attempts = 4
			result: Dict[str, Any] = {"ok": False, "action": "none", "reason": "not-attempted"}
			for attempt in range(1, max_attempts + 1):
				result = self._click_next_lecture_or_module()
				if result.get("ok"):
					break

				reason = str(result.get("reason") or "")
				action = str(result.get("action") or "")
				if attempt < max_attempts and reason in {"click-failed", "no-modules"}:
					self._log(
						f"Navigation retry {attempt}/{max_attempts} action={action} reason={reason}"
					)
					time.sleep(0.8 + (attempt * 0.2))
					continue
				break

			if result.get("ok"):
				self._log(f"Navigation success: {result.get('action')}")
				next_key = str(result.get("lectureKey") or "").strip().lower()
				if next_key:
					self.last_known_lecture_key = next_key
					self.last_known_lecture_label = next_key

				self.active_frame = None
				self.current_video_key = None
				self.last_ended_video_key = None
				self.missing_video_ticks = 0
				self.stuck_paused_ticks = 0
				self.last_observed_time = -1.0
				self.last_play_attempt_at = 0.0
				self.last_forced_unpause_at = 0.0
				self.last_rate_apply_at = 0.0
				self.rebind_not_before = time.time() + REBIND_DELAY_AFTER_NAV_SECONDS
				time.sleep(NAVIGATION_SETTLE_SECONDS)
				self._post_navigation_start(next_key, ended_video_key)
			else:
				reason = result.get("reason") or "unknown"
				action = result.get("action") or "none"
				self._log(f"Navigation skipped: action={action}, reason={reason}")
		except PlaywrightError as error:
			self._log(f"Navigation error: {error}")
		finally:
			self.navigation_in_progress = False

	def run(self) -> None:
		self._log("Automation started. Press Ctrl+C to stop.")

		while True:
			if self.page.is_closed():
				self._log("Page was closed. Stopping automation.")
				return

			self._sync_manual_lecture_switch()

			frame = self._ensure_active_frame()
			if not frame:
				time.sleep(POLL_INTERVAL_SECONDS)
				continue

			video_key = self._video_key_from_frame(frame)
			if video_key and video_key != self.current_video_key:
				self.current_video_key = video_key
				self.last_ended_video_key = None
				self.missing_video_ticks = 0
				self.last_play_attempt_at = 0.0
				self.last_forced_unpause_at = 0.0
				self.last_rate_apply_at = 0.0
				self._log(f"Bound to video: {video_key}")
				self._apply_playback_rate(frame, force=True)
				self._request_play("new-video", force=True)

			video_state = self._read_video_state(frame)
			if not video_state:
				self.missing_video_ticks += 1
				if self.missing_video_ticks in (1, BLACK_PLAYER_SOFT_RECOVERY_TICKS):
					self._log(f"No <video> element found in player frame (ticks={self.missing_video_ticks}).")

				if self.missing_video_ticks >= BLACK_PLAYER_SOFT_RECOVERY_TICKS:
					self._recover_black_player(frame)

				if self.missing_video_ticks >= BLACK_PLAYER_HARD_RECOVERY_TICKS:
					self._log("Hard recovery: reloading page because player remained black for too long.")
					try:
						self.page.reload(wait_until="domcontentloaded")
						self.active_frame = None
						self.current_video_key = None
						self.last_play_attempt_at = 0.0
						self.rebind_not_before = time.time() + 1.0
					except PlaywrightError as error:
						self._log(f"Hard recovery reload failed: {error}")
					self.missing_video_ticks = 0
					time.sleep(1.0)
					continue

				self._request_play("video-element-missing")
				time.sleep(POLL_INTERVAL_SECONDS)
				continue

			self.missing_video_ticks = 0

			if abs(float(video_state.get("playbackRate") or 1.0) - TARGET_PLAYBACK_RATE) > 0.05:
				self._apply_playback_rate(frame)

			current_time = float(video_state["currentTime"])
			duration = float(video_state["duration"])
			ended = bool(video_state["ended"]) or (duration > 0 and current_time >= (duration - 0.3))

			# Ended/near-end videos are expected to stay paused; never treat that as "stuck".
			if ended:
				self.stuck_paused_ticks = 0
			elif video_state["paused"] and abs(current_time - self.last_observed_time) < 0.05:
				self.stuck_paused_ticks += 1
			else:
				self.stuck_paused_ticks = 0
			self.last_observed_time = current_time

			if not ended and self.stuck_paused_ticks >= STUCK_PAUSED_TICKS_FOR_RECOVERY:
				now = time.time()
				if now - self.last_stuck_recovery_at >= STUCK_RECOVERY_COOLDOWN_SECONDS:
					self.last_stuck_recovery_at = now
					self._log(
						f"Playback stuck at t={current_time:.1f}s while paused; rebinding to selected lecture."
					)
					self.active_frame = None
					self.last_play_attempt_at = 0.0
					self.rebind_not_before = time.time() + 0.4
					self._reclick_current_lecture()
					self._force_unpause(frame, "stuck-paused-recovery", force=True)
					self._request_play("stuck-paused-recovery", force=True)
				self.stuck_paused_ticks = 0

			now = time.time()
			if now - self.last_status_log_at >= 10:
				current = video_state["currentTime"]
				self._log(
					f"State: t={current:.0f}/{duration:.0f}s rate={float(video_state.get('playbackRate') or 1.0):.2f}x paused={video_state['paused']} ended={video_state['ended']}"
				)
				self.last_status_log_at = now

			if ended:
				if self.current_video_key and self.current_video_key != self.last_ended_video_key:
					self.last_ended_video_key = self.current_video_key
					self._handle_video_ended()

				time.sleep(POLL_INTERVAL_SECONDS)
				continue

			if video_state["paused"]:
				self._force_unpause(frame, "paused-watchdog")
				self._request_play("paused-or-stalled")

			time.sleep(POLL_INTERVAL_SECONDS)


def launch_browser(playwright: Any) -> Browser:
	launch_args = [
		"--start-maximized",
		"--autoplay-policy=no-user-gesture-required",
		"--disable-features=BlockThirdPartyCookies",
	]

	try:
		browser = playwright.chromium.launch(
			channel="chrome",
			headless=False,
			args=launch_args,
		)
		print("[VTU Playwright Bot] Using installed Google Chrome channel.")
		return browser
	except PlaywrightError as error:
		print(f"[VTU Playwright Bot] Chrome channel launch failed, falling back to bundled Chromium: {error}")
		return playwright.chromium.launch(headless=False, args=launch_args)


def main() -> int:
	target_url = TARGET_URL
	if len(sys.argv) > 1 and sys.argv[1].strip():
		target_url = sys.argv[1].strip()

	print("[VTU Playwright Bot] Launching browser...")
	print(f"[VTU Playwright Bot] Opening: {target_url}")

	with sync_playwright() as playwright:
		browser = launch_browser(playwright)
		context = browser.new_context(no_viewport=True)
		page = context.new_page()

		page.goto(target_url, wait_until="domcontentloaded")

		print("\n[VTU Playwright Bot] Login flow is manual.")
		print("[VTU Playwright Bot] After login, navigate to the target learning page.")
		print("[VTU Playwright Bot] Then return to this terminal and press Enter to start automation.")
		input("\nPress Enter to start the bot... ")

		bot = VtuPlaywrightBot(page)
		lecture_state = bot._read_current_lecture_state()
		if lecture_state:
			bot.last_known_lecture_key = lecture_state["key"]
			bot.last_known_lecture_label = lecture_state["label"]
		bot.kickstart_playback()

		try:
			bot.run()
		except KeyboardInterrupt:
			print("\n[VTU Playwright Bot] Stopped by user.")
		finally:
			context.close()
			browser.close()

	return 0


if __name__ == "__main__":
	raise SystemExit(main())
