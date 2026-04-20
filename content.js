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

	function sleep(ms) {
		return new Promise((resolve) => {
			setTimeout(resolve, typeof ms === "number" ? ms : 0);
		});
	}

	function createController() {
		const state = {
			running: false,
			syncTimeoutId: null,
			delayedPlayTimeoutId: null,
			lastPlayAttemptAt: 0,
			pageEventsAttached: false,
			messageListenerAttached: false,
			activeIframe: null,
			activeVideoKey: null,
			lastHandshakeVideoKey: null,
			navigationInProgress: false,
			navigationLocked: false,
			lastEndedVideoKey: null,
			lastKnownLectureLabel: null,
			requiresRebind: true,
			rebindNotBeforeTs: 0
		};

		function isVisibleElement(element) {
			if (!element || !(element instanceof HTMLElement)) {
				return false;
			}

			const rect = element.getBoundingClientRect();
			const style = window.getComputedStyle(element);
			if (style.display === "none" || style.visibility === "hidden" || Number(style.opacity) === 0) {
				return false;
			}

			const hasSize = rect.width > 150 && rect.height > 80;
			const withinViewport =
				rect.bottom > 0 &&
				rect.right > 0 &&
				rect.top < window.innerHeight &&
				rect.left < window.innerWidth;

			return hasSize && withinViewport;
		}

		function getYoutubeIframes() {
			return Array.from(
				document.querySelectorAll(
					"iframe[src*='youtube'], iframe[src*='youtube-nocookie.com'], iframe[src*='youtu.be']"
				)
			);
		}

		function isYoutubeIframeElement(element) {
			if (!element || !(element instanceof HTMLIFrameElement)) {
				return false;
			}

			const src = (element.getAttribute("src") || element.src || "").toLowerCase();
			return src.includes("youtube") || src.includes("youtube-nocookie.com") || src.includes("youtu.be");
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

		function setActiveIframe(iframe) {
			if (!iframe || !iframe.contentWindow || !iframe.isConnected) {
				state.activeIframe = null;
				state.activeVideoKey = null;
				state.lastHandshakeVideoKey = null;
				state.requiresRebind = true;
				return null;
			}

			if (state.activeIframe && state.activeIframe !== iframe) {
				state.lastHandshakeVideoKey = null;
			}

			state.activeIframe = iframe;
			state.activeVideoKey = getVideoKeyFromIframe(iframe);
			state.requiresRebind = false;
			state.rebindNotBeforeTs = 0;
			return iframe;
		}

		function getIframeByContentWindow(targetWindow) {
			if (!targetWindow) {
				return null;
			}

			const iframes = getYoutubeIframes();
			for (const iframe of iframes) {
				if (iframe && iframe.contentWindow === targetWindow) {
					return iframe;
				}
			}

			return null;
		}

		function refreshActiveIframe() {
			if (state.activeIframe && state.activeIframe.isConnected && state.activeIframe.contentWindow) {
				state.activeVideoKey = getVideoKeyFromIframe(state.activeIframe);
				return state.activeIframe;
			}

			if (state.activeIframe && (!state.activeIframe.isConnected || !state.activeIframe.contentWindow)) {
				setActiveIframe(null);
			}

			if (!state.requiresRebind) {
				return null;
			}

			if (Date.now() < state.rebindNotBeforeTs) {
				return null;
			}

			const iframe = getBestIframe();
			if (!iframe) {
				return null;
			}

			return setActiveIframe(iframe);
		}

		function markIframeRebindRequired(minDelayMs) {
			const delay = Math.max(0, typeof minDelayMs === "number" ? minDelayMs : 0);

			setActiveIframe(null);
			state.requiresRebind = true;
			state.rebindNotBeforeTs = Date.now() + delay;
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

		function requestAutoplayForVideo(videoKey) {
			if (!videoKey) {
				return false;
			}

			// One play command per new lecture bind keeps autoplay working without repeated resets.
			return requestPlayWithCooldown("new-video-bind", 400);
		}

		function requestPlayWithCooldown(reason, cooldownMs) {
			const now = Date.now();
			const cooldown = typeof cooldownMs === "number" ? cooldownMs : 5000;

			if (now - state.lastPlayAttemptAt < cooldown) {
				return false;
			}

			const sent = playVideo();
			if (sent) {
				state.lastPlayAttemptAt = now;
				log("Play requested.", { reason });
			}

			return sent;
		}

		function ensurePlayerSubscriptionForCurrentVideo() {
			refreshActiveIframe();
			const currentKey = state.activeVideoKey;

			if (!currentKey) {
				return false;
			}

			if (state.lastHandshakeVideoKey === currentKey) {
				return true;
			}

			sendListeningHandshake();
			state.lastHandshakeVideoKey = currentKey;
			requestAutoplayForVideo(currentKey);
			return true;
		}

		function syncPlayerState() {
			if (!state.running) {
				return false;
			}

			const subscribed = ensurePlayerSubscriptionForCurrentVideo();
			updateCurrentLectureHint();
			return subscribed;
		}

		function schedulePlayerSync(reason, delayMs) {
			if (!state.running) {
				return;
			}

			const delay = typeof delayMs === "number" ? delayMs : 120;

			if (state.syncTimeoutId) {
				clearTimeout(state.syncTimeoutId);
			}

			state.syncTimeoutId = setTimeout(() => {
				state.syncTimeoutId = null;
				syncPlayerState(reason || "scheduled-sync");
			}, delay);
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
			await sleep(350);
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

		async function navigateToNextLectureOrModule(trigger) {
			if (!state.running || state.navigationInProgress) {
				return false;
			}

			state.navigationInProgress = true;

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

				let rows = getLectureRows(currentModule);
				if (!rows.length) {
					await sleep(250);
					rows = getLectureRows(currentModule);
				}
				const currentLectureIndex = getCurrentLectureIndex(rows);

				if (currentLectureIndex >= 0 && currentLectureIndex + 1 < rows.length) {
					const nextLecture = rows[currentLectureIndex + 1];
					clickElement(nextLecture);
					markIframeRebindRequired(700);
					log("Navigating to next lecture.", { trigger });
					schedulePlayerSync("next-lecture-click", 900);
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
					await sleep(350);
					nextRows = getLectureRows(nextModule);
				}

				if (!nextRows.length) {
					warn("Next module opened but no lecture rows were found.");
					return false;
				}

				clickElement(nextRows[0]);
				markIframeRebindRequired(700);
				log("Navigating to first lecture of next module.", { trigger });
				schedulePlayerSync("next-module-click", 900);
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

			const currentVideoKey = state.activeVideoKey || state.lastHandshakeVideoKey || "unknown-video";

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
					state.delayedPlayTimeoutId = null;

					if (!state.running || state.navigationInProgress) {
						return;
					}

					requestPlayWithCooldown("state-recovery", 5000);
				}, 280);
				return;
			}

			if (playerState === 1) {
				if (state.delayedPlayTimeoutId) {
					clearTimeout(state.delayedPlayTimeoutId);
					state.delayedPlayTimeoutId = null;
				}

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

			const sourceIframe = getIframeByContentWindow(event.source);
			if (!sourceIframe) {
				return;
			}

			if (state.requiresRebind && Date.now() < state.rebindNotBeforeTs) {
				return;
			}

			if (state.activeIframe && sourceIframe !== state.activeIframe && !state.requiresRebind) {
				return;
			}

			if (state.activeIframe !== sourceIframe) {
				setActiveIframe(sourceIframe);
			}

			const playerState = Number(data.info);
			if (Number.isNaN(playerState)) {
				return;
			}

			onPlayerStateChanged(playerState);
		}

		function onDocumentClick(event) {
			if (!state.running) {
				return;
			}

			const target = event.target instanceof Element ? event.target : null;
			if (!target) {
				return;
			}

			const lectureRow = target.closest("div.cursor-pointer");
			if (!lectureRow) {
				return;
			}

			if (!/\bLec\s*\d+\b/i.test(normalizeText(lectureRow.textContent))) {
				return;
			}

			state.lastKnownLectureLabel = getLectureLabel(lectureRow);
			markIframeRebindRequired(500);
			schedulePlayerSync("lecture-click", 700);
		}

		function onDocumentLoad(event) {
			if (!state.running) {
				return;
			}

			const target = event.target;
			if (!isYoutubeIframeElement(target)) {
				return;
			}

			if (state.requiresRebind && Date.now() < state.rebindNotBeforeTs) {
				return;
			}

			if (!state.requiresRebind && state.activeIframe && state.activeIframe !== target) {
				return;
			}

			setActiveIframe(target);
			schedulePlayerSync("iframe-load", 100);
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

		function ensurePageEvents() {
			if (state.pageEventsAttached) {
				return;
			}

			document.addEventListener("click", onDocumentClick, true);
			document.addEventListener("load", onDocumentLoad, true);
			state.pageEventsAttached = true;
		}

		function removePageEvents() {
			if (!state.pageEventsAttached) {
				return;
			}

			document.removeEventListener("click", onDocumentClick, true);
			document.removeEventListener("load", onDocumentLoad, true);
			state.pageEventsAttached = false;
		}

		function start() {
			if (state.running) {
				log("Controller already running. Skipping duplicate start.");
				return;
			}

			state.running = true;
			state.requiresRebind = true;
			state.rebindNotBeforeTs = 0;
			ensureWindowMessageListener();
			ensurePageEvents();
			schedulePlayerSync("start", 0);
			log("Controller started.");
		}

		function stop(reason) {
			if (!state.running && !state.messageListenerAttached) {
				return;
			}

			state.running = false;
			state.navigationInProgress = false;
			state.navigationLocked = false;
			state.lastPlayAttemptAt = 0;
			setActiveIframe(null);
			state.rebindNotBeforeTs = 0;

			if (state.syncTimeoutId) {
				clearTimeout(state.syncTimeoutId);
				state.syncTimeoutId = null;
			}

			if (state.delayedPlayTimeoutId) {
				clearTimeout(state.delayedPlayTimeoutId);
				state.delayedPlayTimeoutId = null;
			}

			removePageEvents();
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
