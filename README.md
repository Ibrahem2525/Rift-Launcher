# Rift Launcher 🚀

A lightweight Windows desktop launcher built with Python and PySide6, featuring an expandable deck interface and live command preview.

## ✨ Features
- **Instant Activation:** Toggle quickly using `Alt + Space`.
- **Background App Indexing:** Scans Start Menu and Desktop `.lnk` shortcuts in the background using `QThreadPool`.
- **Smart Utilities:** Built-in AST-safe calculator (copies result to clipboard), system commands (`shutdown`, `restart`, `taskmgr`, `lock`), direct URLs, and Google/YouTube search (`g ...`, `yt ...`).
- **Split Deck & Live Preview:** Borderless pill bar that expands smoothly into a command list and live preview pane with `↑↓` navigation, `Enter` execution, and `Esc` or outside-click dismissal.
- **Single-Instance & Focus Wake:** Uses a named Windows mutex and `WM_WAKE` window message so launching it again focuses the running instance instead of spawning duplicates.

## 📥 How to Download & Use
1. Go to the **Releases** section on the right side of this repository.
2. Download the latest `rift_launcher.zip` (or standalone `Rift Launcher.exe`).
3. Extract the files if using a ZIP and run `Rift Launcher.exe` (runs with no console window).
4. Press `Alt + Space` anywhere on your screen to open the search bar and start typing.
