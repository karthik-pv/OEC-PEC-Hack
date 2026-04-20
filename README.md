# VTU Playwright Bot (Python)

This migrates the extension workflow to Python + Playwright.

## What It Does

- Opens the VTU learning URL in a visible Chromium browser.
- Lets you login manually.
- Waits for you to press Enter in terminal to start automation.
- Starts/recovers playback when paused (throttled, no aggressive loops).
- Moves to next lecture or next module when current lecture ends.
- Uses page UI interactions (lecture/module clicks) and YouTube frame interactions.

## Target URL

Default target URL is:

`https://online.vtu.ac.in/student/learning/1-municipal-solid-waste-management`

You can also pass a different URL as the first CLI argument.

## Setup

1. Open terminal in this folder:
   `playwright_vtu_bot`
2. Create and activate a virtual environment (recommended).
3. Install dependencies:
   `pip install -r requirements.txt`
4. Install browser binaries:
   `python -m playwright install chromium`

## Run

`python run_vtu_bot.py`

Optional custom URL:

`python run_vtu_bot.py "https://online.vtu.ac.in/student/learning/1-municipal-solid-waste-management"`

## Usage Flow

1. Script opens the URL.
2. Login manually.
3. Navigate to the target course page.
4. Select the video from where you want the videos to play continuously
5. Press Enter in terminal.
6. Bot starts autoplay + pause recovery + auto-next.
7. You go make better use of your life :)

## Stop

Press `Ctrl+C` in terminal.
