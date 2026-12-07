# Screen Grid Ranker

Reads a table on your screen that can't be copied or exported, then ranks every row from "safe to remove" to "leave alone".

It was built for one job, ranking idle user sessions in a desktop app with no export button, but the approach works for any grid you can see and can't copy. The tool only ranks and suggests. It never terminates, edits or clicks anything.

![screenshot](docs/screenshot.png)

## How it works

1. **Look.** Every few seconds, only while you are idle, it brings the target window forward, scrolls the grid to the top and screenshots the grid area.
2. **Scroll and repeat.** It scrolls down with the mouse wheel, takes another screenshot, and stops when the picture stops changing.
3. **Read.** Each screenshot is cleaned up (grayscale, selected rows flipped to dark-on-light, upscaled) and read with Tesseract OCR. Common OCR mistakes in IDs and times are corrected.
4. **Stitch.** Overlapping pages are merged into one list. If a page doesn't overlap the previous one, the app warns that rows may be missing.
5. **Rank.** Rules turn every row into a verdict you can read and argue with.
6. **Restore.** Your previous window and mouse position are put back.

It never clicks or selects anything. It only uses the mouse wheel, and it skips a scan when a blocking dialog is open.

## Stack

- Python 3
- Tkinter for the interface
- Pillow for screenshots and image prep
- Tesseract OCR, called as a subprocess
- Windows API through `ctypes` (window focus, mouse wheel, idle time)

No frameworks, no server and no database.

## The rules are data

The code has almost no opinions. Everything that decides an outcome lives in a JSON config file and can be edited in the **Rules & protected users** window while the app runs.

**Score.** Each row gets 0-100 from three weighted parts: how long it has been idle, how little CPU it used, and what screen it is on. A user with several sessions is judged by their most active one.

**Tiers.** The rules decide the tier, and the score orders rows inside it.

| Tier | Meaning |
|---|---|
| MUST GO | Matches a hard rule (for example: on a chosen screen, idle at least N minutes, CPU at most N seconds). Always shown. |
| SUGGESTED | Idle enough to score above the threshold. |
| KEEP | Recently active or below the threshold. |
| PROTECTED | Never suggested. |

**Protection.**
- Protected users, one per line, with wildcards (`admin*`).
- Right-click a user for **Never terminate** or **Protect for today only**. The today-only list clears itself the next day.
- Your own session can be protected automatically.
- A screen scored 0 is never terminated.

**Capacity.** Set a maximum number of spots and how many to keep free, or set a manual number of slots. Must-go rows are always listed, even beyond the number of slots needed.

Every verdict shows its reason, for example `idle 00:42 - CPU 0:03 - all 2 sessions idle`, so you fix a rule instead of the code.

## Setup (Windows)

```
pip install pillow
winget install UB-Mannheim.TesseractOCR
```

Auto-scan needs Windows. The clipboard source (paste rows as text) uses the same ranking engine.

## Usage

1. Run `python screen_grid_ranker.py`.
2. Pick the target window and press **Set grid region**. Drag a box around the grid rows only: skip the header row and the scrollbar.
3. Press **Refresh now** to test one scan.
4. Press **Start live**.
5. Use **Copy terminate list** to copy the users to take out.

## Row format

Each row needs these columns, left to right: name (optional), user ID, client, last accessed (`h:mm:ss`), CPU time (`m:ss`), screen. Change `ROW_RE` and `ID_RE` in the script to match your own grid.

## Troubleshooting

- **No rows found:** the last screenshot and the raw OCR text are saved in your home folder (see `DEBUG_PNG` and `DEBUG_TXT` in the script). Check that the region covers only the rows.
- **Wrong characters or missing rows:** set the OCR language (for example `eng+ara`), lower the scroll step, or enlarge the region.
- **Windows won't focus the target:** close any dialog that has taken focus, then try again.

## Notes for adapting

- Paths and file names (config, debug files) are set at the top of the script.
- The title check for a blocking dialog is in `scan_cycle`. Change it for your app.
- Default protected users in `DEFAULT_CONFIG` are examples. Replace them with your own.

## Limitations

- OCR is never perfect. The tool corrects common mistakes but can still misread a row, so check the list before acting on it.
- Windows only for auto-scan.
- It depends on the app's screen layout. If the layout changes, set the grid region again.

## License

MIT
