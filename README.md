# Ginger Tracker

A lightweight Windows desktop overlay utility for tracking **active work hours** and **completed map submissions** across multiple sequential **Ginger 2025** (`ginger-2025.exe`) sessions.

---

## Downloads

Grab the latest Windows binaries directly from the **[GitHub Releases](https://github.com/decoder000/Ginger_WorkHour_Tracker/releases/latest)** page:

| Package | File | Description |
| :--- | :--- | :--- |
| **Windows Installer** *(Recommended)* | `GingerTrackerSetup.exe` | Installs to `Program Files\GingerTracker`, creates Start Menu & Desktop shortcuts, and registers a standard Windows uninstaller. |
| **Standalone Portable** | `GingerTracker-Portable.exe` | Single-file executable with no installation required. Run directly from any folder or USB drive. |

> **System Requirements:** Windows 10 / Windows 11 (64-bit).

---

## Key Features

- **True Active Worktime Tracking:** Measures focused work time strictly when `ginger-2025.exe` is the active foreground window with real keyboard/mouse input—automatically pausing when you step away, hover idly, or switch applications.
- **Multi-Window Session Support:** Tracks active time and map actions seamlessly across 3–5 sequential Ginger 2025 windows without double-counting.
- **Background Submission Verification:** Queues triggered submissions (`Ctrl + A` or Submit clicks) per window handle so completed maps are still verified and counted even if you immediately switch to another window or program before processing finishes.
- **Topology & Error Guardrails:** Respects Ginger's validation states—blocking submission increments when topology errors or cancellation dialogs occur.
- **Customizable Overlay & Themes:**
  - Compact floating widget with dynamic window layouts.
  - **Dark** and **Light** theme support.
  - Configurable **daily target work hours** and preferences stored locally in `%LOCALAPPDATA%\GingerTracker`.

---

## Tracked Ginger 2025 Hotkeys & Workflow

| Action | Shortcut / Trigger | Tracker Behavior |
| :--- | :--- | :--- |
| **Topology Check** | `Ctrl + T` | Recognizes active QA/validation workflow without false map increments. |
| **Validate & Submit** | `Ctrl + A` / Submit Click | Queues the active Ginger window handle for background completion verification and increments map count once confirmed without errors. |
| **Fetch Next Task** | `Ctrl + D` / Auto-Download | Tracks seamless transition to the next map task in the session. |

---

## Running from Source (Developers)

If you want to run or test the Python source directly instead of using the pre-built `.exe` releases:

1. **Clone the repository:**
   ```powershell
   git clone https://github.com/decoder000/Ginger_WorkHour_Tracker.git
   cd Ginger_WorkHour_Tracker
   ```

2. **Install dependencies:**
   ```powershell
   python -m pip install -e .
   ```

3. **Launch the tracker:**
   ```powershell
   python run_ginger_tracker.py
   ```
   *(Use `pythonw run_ginger_tracker.py` to run without a background console window.)*

4. **Run tests:**
   ```powershell
   python -m pytest
   ```

---

## Project Structure

```text
Ginger_WorkHour_Tracker/
├── assets/               # Application icons and visual assets
├── ginger_tracker/       # Core window telemetry, submission queue, and UI modules
├── tests/                # Automated telemetry and submission verification tests
├── pyproject.toml        # Project metadata and dependencies
└── run_ginger_tracker.py # Application entry point
```

---

## Author

Developed by **Ridowan Ahmed** ([@decoder000](https://github.com/decoder000)).