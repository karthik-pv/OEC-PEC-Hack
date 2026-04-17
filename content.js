(function () {
	const GLOBAL_KEY = "__vtuAutoPlayerController__";
	const STOP_LISTENER_KEY = "__vtuAutoPlayerStopListenerAdded__";
	const LOG_PREFIX = "[VTU Auto Player]";

	function log() {
		console.log(LOG_PREFIX, ...arguments);
	}

	function warn() {
		console.warn(LOG_PREFIX, ...arguments);
	}

	function normalizeText(value) {
		return String(value || "")
			.replace(/\s+/g, " ")
			.trim();
	}

	function safeJsonParse(value) {
		if (typeof value === "string") {
			try {
				return JSON.parse(value);
			} catch {
				return null;
			}
		}

		if (value && typeof value === "object") {
			return value;
		}

		return null;
	}

	function waitFor(predicate, timeoutMs, intervalMs) {
		const timeout = typeof timeoutMs === "number" ? timeoutMs : 8000;
		const interval = typeof intervalMs === "number" ? intervalMs : 200;

		return new Promise((resolve) => {
			const start = Date.now();

			const timer = setInterval(() => {
				let result = false;

				try {
					result = Boolean(predicate());
				} catch {
					result = false;
				}

				if (result) {
					clearInterval(timer);
					resolve(true);
					return;
				}

				if (Date.now() - start >= timeout) {
					clearInterval(timer);
					resolve(false);
				}
			}, interval);
		});
	}

	function createController() {
		const state = {
			running: false,
			loopIntervalId: null,
			delayedPlayTimeoutId: null,
			messageListenerAttached: false,
			activeIframe: null,
			activeVideoKey: null,
			navigationInProgress: false,
			navigationLocked: false,
			lastEndedVideoKey: null,
			lastKnownLectureLabel: null
		};

		function isVisibleElement(element) {
			if (!element || !(element instanceof HTMLElement)) {
				return false;
			}

			const rect = element.getBoundingClientRect();
			return rect.width > 150 && rect.height > 80;
		}

		function getYoutubeIframes() {
			return Array.from(
				document.querySelectorAll(
					"iframe[src*='youtube'], iframe[src*='youtube-nocookie.com'], iframe[src*='youtu.be']"
				)
			);
		}

		function getBestIframe() {
			const iframes = getYoutubeIframes();

			if (!iframes.length) {
				return null;
			}

			const visible = iframes.filter(isVisibleElement);
			const pool = visible.length ? visible : iframes;

			return pool.reduce((best, current) => {
				if (!best) {
					return current;
				}

				const bestRect = best.getBoundingClientRect();
				const currentRect = current.getBoundingClientRect();
				const bestArea = bestRect.width * bestRect.height;
				const currentArea = currentRect.width * currentRect.height;

				return currentArea > bestArea ? current : best;
			}, null);
		}

		function getVideoKeyFromSrc(src) {
			if (!src) {
				return null;
			}

			try {
				const url = new URL(src, window.location.href);
				const pathMatch = url.pathname.match(/\/embed\/([^/?#]+)/i);
				const embedId = pathMatch ? pathMatch[1] : "";
				const directId = url.searchParams.get("v") || "";
				const id = directId || embedId;

				if (id) {
					return id;
				}

				return url.href.split("#")[0];
			} catch {
				return src;
			}
		}

		function getVideoKeyFromIframe(iframe) {
			if (!iframe) {
				return null;
			}

			return getVideoKeyFromSrc(iframe.src || "");
		}

		function refreshActiveIframe() {
			const iframe = getBestIframe();
			state.activeIframe = iframe;
			state.activeVideoKey = getVideoKeyFromIframe(iframe);
			return iframe;
		}

		function postToPlayer(payload) {
			const iframe = refreshActiveIframe();

			if (!iframe || !iframe.contentWindow) {
				return false;
			}

			try {
				iframe.contentWindow.postMessage(JSON.stringify(payload), "*");
				return true;
			} catch {
				return false;
			}
		}

		function sendListeningHandshake() {
			postToPlayer({ event: "listening" });
			postToPlayer({
				event: "command",
				func: "addEventListener",
				args: ["onStateChange"]
			});
		}

		function playVideo() {
			return postToPlayer({
				event: "command",
				func: "playVideo",
				args: []
			});
		}

		function clickElement(element) {
			if (!element) {
				return false;
			}

			try {
				element.scrollIntoView({ behavior: "smooth", block: "center" });
			} catch {}

			try {
				element.click();
				return true;
			} catch {
				return false;
			}
		}

		function isModuleCard(element) {
			if (!element || !(element instanceof HTMLElement)) {
				return false;
			}

			const button = element.querySelector(":scope > h3 > button[aria-expanded]");
			if (!button) {
				return false;
			}

			const text = normalizeText(element.textContent).toLowerCase();
			return /\d+\s*lectures?/.test(text);
		}

		function getModuleCards() {
			const all = Array.from(
				document.querySelectorAll("div[data-state][data-orientation='vertical']")
			);

			const cards = all.filter(isModuleCard);
			if (!cards.length) {
				return [];
			}

			const heading = Array.from(document.querySelectorAll("h1, h2, h3, h4")).find(
				(el) => /course\s*content/i.test(normalizeText(el.textContent))
			);

			if (!heading) {
				return cards;
			}

			const headingTop = heading.getBoundingClientRect().top;
			const nearCourseContent = cards.filter((card) => {
				const top = card.getBoundingClientRect().top;
				return top >= headingTop - 30;
			});

			return nearCourseContent.length ? nearCourseContent : cards;
		}

		function isModuleOpen(moduleCard) {
			if (!moduleCard) {
				return false;
			}

			const button = moduleCard.querySelector(":scope > h3 > button[aria-expanded]");
			const expanded = button && button.getAttribute("aria-expanded") === "true";
			const openState = moduleCard.getAttribute("data-state") === "open";

			return Boolean(expanded || openState);
		}

		async function ensureModuleOpen(moduleCard) {
			if (!moduleCard) {
				return false;
			}

			if (isModuleOpen(moduleCard)) {
				return true;
			}

			const button = moduleCard.querySelector(":scope > h3 > button[aria-expanded]");
			if (!button) {
				return false;
			}

			clickElement(button);
			await waitFor(() => isModuleOpen(moduleCard), 5000, 150);
			return isModuleOpen(moduleCard);
		}

		function getLectureRows(moduleCard) {
			if (!moduleCard) {
				return [];
			}

			return Array.from(moduleCard.querySelectorAll("div.cursor-pointer")).filter((row) => {
				const text = normalizeText(row.textContent);
				return /\bLec\s*\d+\b/i.test(text);
			});
		}

		function getLectureLabel(row) {
			if (!row) {
				return "";
			}

			const text = normalizeText(row.textContent);
			const match = text.match(/Lec\s*\d+\s*:[^\n]*/i);
			return normalizeText(match ? match[0] : text);
		}

		function getCurrentLectureIndex(lectureRows) {
			if (!lectureRows.length) {
				return -1;
			}

			let index = lectureRows.findIndex((row) => /\bPlaying\b/i.test(normalizeText(row.textContent)));
			if (index !== -1) {
				return index;
			}

			index = lectureRows.findIndex((row) => {
				const className = row.className || "";
				return className.includes("bg-primary/10") || className.includes("border-primary/30");
			});
			if (index !== -1) {
				return index;
			}

			if (state.lastKnownLectureLabel) {
				index = lectureRows.findIndex((row) =>
					normalizeText(row.textContent).includes(state.lastKnownLectureLabel)
				);
			}

			return index;
		}

		function getCurrentModuleIndex(moduleCards) {
			if (!moduleCards.length) {
				return -1;
			}

			const byPlaying = moduleCards.findIndex((moduleCard) => {
				const rows = getLectureRows(moduleCard);
				const idx = getCurrentLectureIndex(rows);
				return idx !== -1;
			});

			if (byPlaying !== -1) {
				return byPlaying;
			}

			const byOpen = moduleCards.findIndex(isModuleOpen);
			if (byOpen !== -1) {
				return byOpen;
			}

			return 0;
		}

		function updateCurrentLectureHint() {
			const moduleCards = getModuleCards();
			if (!moduleCards.length) {
				return;
			}

			const moduleIndex = getCurrentModuleIndex(moduleCards);
			if (moduleIndex < 0) {
				return;
			}

			const rows = getLectureRows(moduleCards[moduleIndex]);
			const lectureIndex = getCurrentLectureIndex(rows);

			if (lectureIndex >= 0) {
				state.lastKnownLectureLabel = getLectureLabel(rows[lectureIndex]);
			}
		}

		async function waitForLectureRows(moduleCard, timeoutMs) {
			const found = await waitFor(() => getLectureRows(moduleCard).length > 0, timeoutMs || 8000, 150);
			return found ? getLectureRows(moduleCard) : [];
		}

		async function waitForVideoChange(previousVideoKey) {
			const changed = await waitFor(() => {
				refreshActiveIframe();
				const key = state.activeVideoKey;
				return Boolean(key && key !== previousVideoKey);
			}, 18000, 250);

			if (changed) {
				sendListeningHandshake();
				playVideo();
			}

			return changed;
		}

		async function navigateToNextLectureOrModule(trigger) {
			if (!state.running || state.navigationInProgress) {
				return false;
			}

			state.navigationInProgress = true;
			const previousVideoKey = state.activeVideoKey || getVideoKeyFromIframe(refreshActiveIframe());

			try {
				const moduleCards = getModuleCards();
				if (!moduleCards.length) {
					warn("No module cards found while navigating.");
					return false;
				}

				let currentModuleIndex = getCurrentModuleIndex(moduleCards);
				if (currentModuleIndex < 0) {
					currentModuleIndex = 0;
				}

				const currentModule = moduleCards[currentModuleIndex];
				await ensureModuleOpen(currentModule);

				const rows = getLectureRows(currentModule);
				const currentLectureIndex = getCurrentLectureIndex(rows);

				if (currentLectureIndex >= 0 && currentLectureIndex + 1 < rows.length) {
					const nextLecture = rows[currentLectureIndex + 1];
					clickElement(nextLecture);
					log("Navigating to next lecture.", { trigger });
					await waitForVideoChange(previousVideoKey);
					return true;
				}

				const nextModule = moduleCards[currentModuleIndex + 1];
				if (!nextModule) {
					log("No next module found. Course is likely complete.");
					return false;
				}

				const opened = await ensureModuleOpen(nextModule);
				if (!opened) {
					warn("Failed to open next module.");
					return false;
				}

				let nextRows = getLectureRows(nextModule);
				if (!nextRows.length) {
					nextRows = await waitForLectureRows(nextModule, 10000);
				}

				if (!nextRows.length) {
					warn("Next module opened but no lecture rows were found.");
					return false;
				}

				clickElement(nextRows[0]);
				log("Navigating to first lecture of next module.", { trigger });
				await waitForVideoChange(previousVideoKey);
				return true;
			} catch (error) {
				warn("Navigation failed:", error);
				return false;
			} finally {
				state.navigationInProgress = false;
			}
		}

		async function handleVideoEnded() {
			if (!state.running) {
				return;
			}

			if (state.navigationLocked || state.navigationInProgress) {
				return;
			}

			refreshActiveIframe();
			const currentVideoKey = state.activeVideoKey || "unknown-video";

			if (state.lastEndedVideoKey === currentVideoKey) {
				return;
			}

			state.lastEndedVideoKey = currentVideoKey;
			state.navigationLocked = true;

			try {
				await navigateToNextLectureOrModule("video-ended");
			} finally {
				state.navigationLocked = false;
			}
		}

		function onPlayerStateChanged(playerState) {
			if (!state.running) {
				return;
			}

			if (playerState === -1 || playerState === 2 || playerState === 5) {
				if (state.delayedPlayTimeoutId) {
					clearTimeout(state.delayedPlayTimeoutId);
				}

				state.delayedPlayTimeoutId = setTimeout(() => {
					if (!state.running) {
						return;
					}
					playVideo();
				}, 250);
				return;
			}

			if (playerState === 1) {
				state.navigationLocked = false;
				updateCurrentLectureHint();
				return;
			}

			if (playerState === 0) {
				void handleVideoEnded();
			}
		}

		function onWindowMessage(event) {
			if (!state.running) {
				return;
			}

			const data = safeJsonParse(event.data);

			if (!data || data.event !== "onStateChange") {
				return;
			}

			refreshActiveIframe();

			if (
				state.activeIframe &&
				state.activeIframe.contentWindow &&
				event.source &&
				event.source !== state.activeIframe.contentWindow
			) {
				return;
			}

			const playerState = Number(data.info);
			if (Number.isNaN(playerState)) {
				return;
			}

			onPlayerStateChanged(playerState);
		}

		function ensureWindowMessageListener() {
			if (state.messageListenerAttached) {
				return;
			}

			window.addEventListener("message", onWindowMessage);
			state.messageListenerAttached = true;
		}

		function removeWindowMessageListener() {
			if (!state.messageListenerAttached) {
				return;
			}

			window.removeEventListener("message", onWindowMessage);
			state.messageListenerAttached = false;
		}

		function loopTick() {
			if (!state.running) {
				return;
			}

			refreshActiveIframe();
			sendListeningHandshake();
			updateCurrentLectureHint();

			if (!state.navigationInProgress) {
				playVideo();
			}
		}

		function start() {
			if (state.running) {
				log("Controller already running. Skipping duplicate start.");
				return;
			}

			state.running = true;
			ensureWindowMessageListener();

			if (state.loopIntervalId) {
				clearInterval(state.loopIntervalId);
			}

			loopTick();
			state.loopIntervalId = setInterval(loopTick, 4000);
			log("Controller started.");
		}

		function stop(reason) {
			if (!state.running && !state.messageListenerAttached) {
				return;
			}

			state.running = false;
			state.navigationInProgress = false;
			state.navigationLocked = false;

			if (state.loopIntervalId) {
				clearInterval(state.loopIntervalId);
				state.loopIntervalId = null;
			}

			if (state.delayedPlayTimeoutId) {
				clearTimeout(state.delayedPlayTimeoutId);
				state.delayedPlayTimeoutId = null;
			}

			removeWindowMessageListener();
			log("Controller stopped.", reason || "");
		}

		function isRunning() {
			return state.running;
		}

		return {
			start,
			stop,
			isRunning
		};
	}

	function ensureStopMessageListener() {
		if (window[STOP_LISTENER_KEY]) {
			return;
		}

		chrome.runtime.onMessage.addListener((message) => {
			if (message && message.type === "STOP") {
				const controller = window[GLOBAL_KEY];
				if (controller && typeof controller.stop === "function") {
					controller.stop("popup-stop");
				}
			}
		});

		window[STOP_LISTENER_KEY] = true;
	}

	ensureStopMessageListener();

	if (!window[GLOBAL_KEY]) {
		window[GLOBAL_KEY] = createController();
	}

	const controller = window[GLOBAL_KEY];
	if (controller && typeof controller.start === "function") {
		controller.start();
	}
})();
