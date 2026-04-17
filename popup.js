const btn = document.getElementById("toggleBtn");

// Initialize UI
chrome.storage.local.get(["vtu_running"], (res) => {
  updateUI(res.vtu_running || false);
});

btn.addEventListener("click", async () => {
  try {
    const [tab] = await chrome.tabs.query({
      active: true,
      currentWindow: true
    });

    if (!tab || !tab.url.includes("online.vtu.ac.in")) {
      alert("Open VTU course page first");
      return;
    }

    const res = await chrome.storage.local.get(["vtu_running"]);
    const isRunning = res.vtu_running || false;

    if (isRunning) {
      // STOP
      try {
        await chrome.tabs.sendMessage(tab.id, { type: "STOP" });
      } catch (e) {
        console.log("No content script to stop");
      }

      await chrome.storage.local.set({ vtu_running: false });
      updateUI(false);
    } else {
      // START
      await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        files: ["content.js"]
      });

      await chrome.storage.local.set({ vtu_running: true });
      updateUI(true);
    }

  } catch (err) {
    console.error("Popup error:", err);
  }
});

function updateUI(running) {
  if (running) {
    btn.textContent = "STOP";
    btn.className = "off";
  } else {
    btn.textContent = "START";
    btn.className = "on";
  }
}