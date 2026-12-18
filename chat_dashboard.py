"""Chart dashboard for Google Chat Takeout data.

On your computer:  python -m streamlit run chat_dashboard.py
                   (reads the Takeout folder directly, or upload a chat)
On Streamlit Cloud: upload a chat's messages.json, or a small .zip of its folder.
"""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections import Counter
from datetime import datetime, timedelta
from itertools import groupby
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

from msg_json_conv import CHAT_GAP, LOCAL_TZ, format_gap, get_text, get_when


def _newest_takeout_groups():
    """The 'Groups' folder of the newest Takeout download in ~/Downloads, if any."""
    found = sorted(Path.home().glob("Downloads/takeout-*/Takeout/Google Chat/Groups"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    return str(found[0]) if found else ""


# Last Takeout folder picked on this computer (kept in your home folder, not in the repo)
SETTINGS_FILE = Path.home() / ".chat_charts.json"


def _remembered_folder():
    try:
        folder = json.loads(SETTINGS_FILE.read_text(encoding="utf-8")).get("takeout_folder", "")
        return folder if folder and Path(folder).is_dir() else ""
    except (OSError, ValueError):
        return ""


def find_groups(folder):
    """The Groups folder (the one holding one folder per chat) inside whatever was picked:
    the takeout-... download, Takeout, Google Chat, Groups, or a single chat's folder."""
    p = Path(folder.strip().strip('"')) if folder else None
    if not p or not p.is_dir():
        return None
    if (p / "messages.json").is_file():  # a single chat folder
        return p.parent
    for sub in ("", "Groups", "Google Chat/Groups", "Takeout/Google Chat/Groups",
                "*/Takeout/Google Chat/Groups", "*/Google Chat/Groups"):
        for cand in (sorted(p.glob(sub)) if "*" in sub else [p / sub]):
            if cand.is_dir() and any(cand.glob("*/messages.json")):
                return cand
    return None


def pick_folder():
    """Open the normal Windows/Mac folder picker on this computer. Runs in its own process
    so it can't freeze the app. Returns "" if cancelled or if there's no screen."""
    code = ("import tkinter as tk; from tkinter import filedialog; r = tk.Tk(); r.withdraw(); "
            "r.attributes('-topmost', True); "
            "print(filedialog.askdirectory(parent=r, title='Pick your Google Takeout folder') or '')")
    try:
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             timeout=600, encoding="utf-8")
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _browse_clicked():
    folder = pick_folder()
    if folder:
        st.session_state["takeout_folder"] = str(Path(folder))


DEFAULT_GROUPS = _remembered_folder() or _newest_takeout_groups()
# Reading a folder by path only makes sense on your own computer. On a hosted (Linux)
# server it would let visitors point the app at the server's files, so it's upload only.
ALLOW_FOLDER = (not os.environ.get("CHAT_CHARTS_UPLOAD_ONLY")
                and (bool(DEFAULT_GROUPS) or sys.platform in ("win32", "darwin")))
MAX_UNZIPPED = 500 * 1024 * 1024  # bytes, so one zip can't fill the server's disk
# Picking a whole folder needs Streamlit 1.49 or newer
ST_VERSION = tuple(int(n) for n in st.__version__.split(".")[:2])
CAN_UPLOAD_FOLDER = ST_VERSION >= (1, 49)
# Newer Streamlit renamed the "fill the page width" option
FULL_WIDTH = {"width": "stretch"} if ST_VERSION >= (1, 55) else {"use_container_width": True}
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".bmp")

# One emoji = a base symbol plus any skin tone / variation selector, and
# emojis glued together with zero-width joiners (👨‍👩‍👧 counts as 1). Flags are 2 letters.
_EMOJI_BASE = "[\U0001F300-\U0001FAFF☀-➿⬀-⯿←-⇿⌀-⏿©®‼⁉™ℹ〰〽㊗㊙]"
_EMOJI_MOD = "[️\U0001F3FB-\U0001F3FF]*"
EMOJI_RE = re.compile(
    rf"[\U0001F1E6-\U0001F1FF]{{2}}|{_EMOJI_BASE}{_EMOJI_MOD}(?:‍{_EMOJI_BASE}{_EMOJI_MOD})*"
)


def stretchy(word):
    """Regex for a word where any letter or emoji may be held down longer.
    'hello' -> h+e+l{2,}o+  so it matches hello, helloooo, hhheeelllooo
    (but not 'helo': each run must be at least as long as in what you typed).
    A run of the same emoji counts as one match: 😂 matches all of 😂😂😂."""
    out = []
    units = [m.group(0) for m in re.finditer(rf"{EMOJI_RE.pattern}|.", word, re.DOTALL)]
    for unit, same in groupby(units):
        run = len(list(same))
        if EMOJI_RE.fullmatch(unit):
            # an emoji can be several characters, and its invisible "colour" mark is optional
            one = "(?:" + "".join(re.escape(c) + "\ufe0f?" for c in unit if c != "\ufe0f") + ")"
        else:
            one = re.escape(unit)
            if not unit.isalpha():
                out.append(one * run)
                continue
        out.append(f"{one}+" if run == 1 else f"{one}{{{run},}}")
    return "".join(out)


def count_words(text):
    """Words with emojis taken out, and how many emojis there were.
    'lol 😂😂' -> 1 word, 2 emojis.  'hi😂' -> 1 word, 1 emoji."""
    emojis = len(EMOJI_RE.findall(text))
    words = len(EMOJI_RE.sub(" ", text).split())
    return {"words_plain": words, "emojis": emojis}
WEEKDAYS =["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

st.set_page_config(page_title="Chat Charts", page_icon="💬", layout="wide")


# ---------- loading ----------

def list_chats(groups_dir):
    """Every chat folder that has messages.json -> a readable label.
    Not cached, so files added/restored show up on the next refresh."""
    groups = Path(groups_dir)
    infos = {}
    skipped = []
    for folder in sorted(groups.iterdir()):
        if not folder.is_dir():
            continue
        if not (folder / "messages.json").exists():
            skipped.append(folder.name)
            continue
        try:
            info = json.loads((folder / "group_info.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = {}
        infos[folder.name] = info

    # "Me" = the person who is a member of the most chats
    seen = Counter(m.get("name") for info in infos.values() for m in info.get("members", []))
    # (can't tell from a single chat, so then everyone is listed)
    me = seen.most_common(1)[0][0] if seen and len(infos) > 1 else ""

    # Biggest chats first (file size is a quick stand-in for message count)
    order = sorted(infos, key=lambda n: (groups / n / "messages.json").stat().st_size, reverse=True)
    chats = {}
    for name in order:
        info = infos[name]
        if info.get("name"):
            label = f"Space: {info['name']}"
        else:
            others = [m.get("name", "?") for m in info.get("members", []) if m.get("name") != me]
            label = "DM: " + (", ".join(others) or "just you")
        chats[f"{label}  ({name})"] = str(groups / name / "messages.json")
    return chats, me, skipped


def _copy_chats(files, dest, limit=None):
    """Copy each chat folder (any folder with a messages.json) into dest.
    files: (path with "/" separators, function that opens it) for every file."""
    files = [(*path.rpartition("/")[::2], opener) for path, opener in files]
    parents = sorted({parent for parent, name, _ in files if name == "messages.json"})
    if not parents:
        raise ValueError("no messages.json inside")
    folders = {}
    for n, parent in enumerate(parents, 1):
        name = re.sub(r"[^\w\- ]+", "_", parent.rpartition("/")[2]) or "chat"
        folders[parent] = dest / (f"{name} {n}" if (dest / name).exists() else name)
        folders[parent].mkdir()
    left = limit
    for parent, name, opener in files:
        # only plain file names, so nothing can be written outside dest
        if parent not in folders or not name or re.search(r'[\\:]', name) or name == "..":
            continue
        with opener() as src, open(folders[parent] / name, "wb") as out:
            while chunk := src.read(1 << 20):
                if limit:
                    left -= len(chunk)
                    if left < 0:
                        raise ValueError(f"more than {limit >> 20} MB when unzipped")
                out.write(chunk)


def _unzip_chats(upload, dest):
    with zipfile.ZipFile(upload) as zf:
        _copy_chats([(i.filename, lambda i=i: zf.open(i)) for i in zf.infolist() if not i.is_dir()],
                    dest, MAX_UNZIPPED)


def _check_chat(folder):
    """Raise ValueError if messages.json isn't a chat; fill in a missing group_info.json."""
    with open(folder / "messages.json", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        raise ValueError("not a Google Chat messages.json")
    if not (folder / "group_info.json").exists():
        names = Counter((m.get("creator") or {}).get("name") for m in data["messages"])
        names.pop(None, None)
        info = {"members": [{"name": n} for n, _ in names.most_common(5)]}
        (folder / "group_info.json").write_text(json.dumps(info), encoding="utf-8")


def save_uploads(uploads):
    """Put uploaded files in a temp folder laid out like Takeout's 'Groups' folder.
    Each browser session gets its own folder, deleted when the session ends."""
    key = tuple(u.file_id for u in uploads)
    if st.session_state.get("upload_key") == key:
        return st.session_state["upload_dir"].name, st.session_state["upload_errors"]
    tmp = tempfile.TemporaryDirectory(prefix="chat_charts_", ignore_cleanup_errors=True)
    root, errors = Path(tmp.name), []
    in_folder = [u for u in uploads if "/" in u.name]  # from the folder picker: "DM x/messages.json"
    if in_folder:
        try:
            _copy_chats([(u.name, lambda u=u: io.BytesIO(u.getbuffer())) for u in in_folder], root)
            for folder in sorted(root.iterdir()):
                _check_chat(folder)
        except (ValueError, OSError) as e:
            errors.append(f"that folder: {e}")
            shutil.rmtree(root, ignore_errors=True)
            root.mkdir(exist_ok=True)
        uploads = [u for u in uploads if u not in in_folder]
    infos = [u for u in uploads if u.name.lower().startswith("group_info")]
    chats_up = [u for u in uploads if u not in infos]
    for n, up in enumerate(chats_up, 1):
        stage = root / f".stage{n}"
        stage.mkdir()
        try:
            if up.name.lower().endswith(".zip"):
                _unzip_chats(up, stage)
            else:
                folder = stage / (re.sub(r"[^\w\- ]+", "_", Path(up.name).stem) or "chat")
                folder.mkdir()
                (folder / "messages.json").write_bytes(up.getbuffer())
                if len(infos) == 1 and len(chats_up) == 1:
                    (folder / "group_info.json").write_bytes(infos[0].getbuffer())
            for folder in sorted(stage.iterdir()):
                _check_chat(folder)
                target = root / folder.name
                folder.rename(root / f"{folder.name} {n}" if target.exists() else target)
        except (ValueError, OSError, RuntimeError, NotImplementedError, zipfile.BadZipFile) as e:
            errors.append(f"{up.name}: {e}")
        shutil.rmtree(stage, ignore_errors=True)
    st.session_state.update(upload_key=key, upload_dir=tmp, upload_errors=errors)
    return tmp.name, errors


@st.cache_data(show_spinner=False, max_entries=5000, ttl="1h")
def thumb_uri(path, _mtime):
    """Small JPEG preview of an image file as a data: URI (None if it can't be read)."""
    import base64
    import io
    from PIL import Image
    try:
        with Image.open(path) as im:
            im.seek(0)  # first frame of GIFs / animated WebP
            im = im.convert("RGB")
            im.thumbnail((160, 160))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=70)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return None


def load_messages(json_path):
    """Re-reads the file if it changed since last time (size/mtime in the cache key)."""
    stat = Path(json_path).stat()
    return _load_messages(json_path, stat.st_size, stat.st_mtime)


@st.cache_data(max_entries=8, ttl="1h", show_spinner="Reading messages…")
def _load_messages(json_path, _size, _mtime):
    """messages.json -> DataFrame with time (UTC), person, text."""
    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)
    rows = []
    for msg in data.get("messages", []):
        when = get_when(msg)
        if not isinstance(when, datetime):
            continue
        files = msg.get("attached_files") or []
        names = [(f.get("original_name") or f.get("export_name") or "").lower() for f in files]
        rows.append({
            "time": when,
            "person": (msg.get("creator") or {}).get("name", "") or "(unknown)",
            "text": get_text(msg),
            "images": sum(n.endswith(IMAGE_EXTS) for n in names),
            # File names of the images, as saved next to messages.json in the export
            # (.name: never a path, so a file can't point outside its chat folder)
            "image_files": [Path(f["export_name"]).name for f, n in zip(files, names)
                            if n.endswith(IMAGE_EXTS) and f.get("export_name")],
            # Only what was typed: no "[Attachment: ...]" / "[Deleted]" labels
            **count_words(msg.get("text") or ""),
        })
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["time"] = pd.to_datetime(df["time"], utc=True)
    return df.sort_values("time", kind="stable").reset_index(drop=True)


# ---------- sidebar ----------

st.sidebar.title("💬 Chat Charts")
use_folder = ALLOW_FOLDER and st.sidebar.radio(
    "Chats from", ["Takeout folder", "Upload"], horizontal=True) == "Takeout folder"
if use_folder:
    st.session_state.setdefault("takeout_folder", DEFAULT_GROUPS)
    picked = st.sidebar.text_input("Takeout folder", key="takeout_folder",
                                   help="The whole Takeout download works: the takeout-… folder, "
                                        "Takeout, Google Chat or Groups. Or paste a path.")
    st.sidebar.button("📁 Browse…", on_click=_browse_clicked, **FULL_WIDTH,
                      help="Pick the folder in a window (it may open behind your browser).")
    groups_dir = find_groups(picked)
    if not groups_dir:
        st.title("💬 Chat Charts")
        st.error("No Google Chat messages found in that folder." if picked.strip() else
                 "Pick your Google Takeout folder to start.")
        st.markdown(
            "Click **Browse…** in the sidebar and pick the folder you unzipped from "
            "[Google Takeout](https://takeout.google.com) (the `takeout-…` folder is fine). "
            "Or paste its path in the box.\n\n"
            "If Takeout split your download into several zips, unzip them all into one folder "
            "so every chat's pictures are in the same place.")
        st.stop()
    if str(groups_dir) != picked:
        st.sidebar.caption(f"Chats found in `{groups_dir}`")
    try:  # remember it for next time
        SETTINGS_FILE.write_text(json.dumps({"takeout_folder": picked}), encoding="utf-8")
    except OSError:
        pass
else:
    as_folder = CAN_UPLOAD_FOLDER and st.sidebar.radio(
        "What to upload", ["File or zip", "Folder (with pictures)"], horizontal=True,
    ) == "Folder (with pictures)"
    if as_folder:
        uploads = st.sidebar.file_uploader(
            "Upload a chat folder", type=["json", *(e[1:] for e in IMAGE_EXTS)],
            accept_multiple_files="directory", key="up_folder",
            help="Pick one chat's folder from Takeout/Google Chat/Groups, not the whole Groups "
                 "folder. Videos and other files are skipped.")
    else:
        uploads = st.sidebar.file_uploader(
            "Upload a chat", type=["json", "zip"], accept_multiple_files=True, key="up_files",
            help="A chat's messages.json, or a .zip of its folder to include pictures.")
    if not uploads:
        st.title("💬 Chat Charts")
        st.markdown(
            "Upload a Google Chat export in the sidebar to see its charts.\n\n"
            "1. Get your data from [Google Takeout](https://takeout.google.com) "
            "(select only **Google Chat**) and unzip it.\n"
            "2. Open `Takeout/Google Chat/Groups` and pick a chat's folder.\n"
            "3. Upload its `messages.json`. To see pictures too, "
            + ("choose **Folder** in the sidebar and pick that chat's folder. Folders with "
               "hundreds of MB of pictures may be too much for a hosted app.\n\n"
               if CAN_UPLOAD_FOLDER else
               "zip that one folder and upload the zip instead (200 MB at most).\n\n") +
            "Uploads are kept in a temporary folder for your session only. "
            "They do go to the server running this app.")
        st.stop()
    groups_dir, upload_errors = save_uploads(uploads)
    for err in upload_errors:
        st.sidebar.error(f"Couldn't read {err}")

chats, me, skipped = list_chats(groups_dir)
if not chats:
    st.error("No chats with a messages.json found.")
    st.stop()

choice = st.sidebar.selectbox(f"Chat ({len(chats)} found)", list(chats))
if skipped:
    st.sidebar.warning(
        f"{len(skipped)} folder(s) skipped because they have no messages.json "
        "(was it moved?):\n\n" + "\n".join(f"- {s}" for s in skipped)
    )
# A hosted server's own clock is UTC, so uploads default to Pacific like the converter
local_offset = datetime.now(None if use_folder else LOCAL_TZ).astimezone(
    None if use_folder else LOCAL_TZ).utcoffset().total_seconds() / 3600
tz_hours = st.sidebar.number_input(
    "Time zone (hours from UTC)", min_value=-12.0, max_value=14.0,
    value=float(local_offset), step=0.5,
    help="Google stores times in UTC. This shifts them to your local time.",
)
gap_minutes = st.sidebar.number_input(
    "Chat gap (minutes)", min_value=0.5, max_value=60.0,
    value=CHAT_GAP.total_seconds() / 60, step=0.5,
    help="Replies closer together than this count as time spent chatting. "
         "Used by every chat-time number and chart.",
)
chat_gap = pd.Timedelta(minutes=gap_minutes)
gap_label = f"{gap_minutes:g} min"
emoji_mode = st.sidebar.radio(
    "Word counts", ["Including emojis", "Excluding emojis"], horizontal=True,
    help="Including: each emoji counts as one word. Excluding: emojis are ignored.",
)

df = load_messages(chats[choice])
if df.empty:
    st.warning("This chat has no messages.")
    st.stop()

df = df.copy()
total_msgs = len(df)  # whole chat; df's index = message position (0-based, oldest first)
df["words"] = df["words_plain"] + (df["emojis"] if emoji_mode == "Including emojis" else 0)
df["local"] = df["time"].dt.tz_localize(None) + pd.Timedelta(minutes=int(tz_hours * 60))

start, end = df["local"].min().date(), df["local"].max().date()
export_time = df["local"].max()  # most recent message in the whole chat = when the export was taken
date_range = st.sidebar.date_input("Date range", (start, end), min_value=start, max_value=end)
if isinstance(date_range, tuple) and len(date_range) == 2:
    lo, hi = date_range
    df = df[(df["local"].dt.date >= lo) & (df["local"].dt.date <= hi)]

all_people = df["person"].value_counts().index.tolist()
people = st.sidebar.multiselect("People", all_people, default=all_people)
if not people:
    st.info("Pick at least one person.")
    st.stop()

# Gaps / chat time use the whole conversation (before the people filter),
# so one person's filter doesn't invent fake gaps.
df["gap"] = df["local"].diff()
df["chat_secs"] = df["gap"].where((df["gap"] >= pd.Timedelta(0)) & (df["gap"] < chat_gap)).dt.total_seconds().fillna(0)
view = df[df["person"].isin(people)].copy()

view["month"] = view["local"].dt.to_period("M").dt.to_timestamp()
view["day"] = view["local"].dt.normalize()
view["hour"] = view["local"].dt.hour
view["weekday"] = view["local"].dt.dayofweek.map(lambda d: WEEKDAYS[d])

# ---------- headline numbers ----------

st.title(choice.split("  (")[0])
c1, c2, c3, c4, c5 = st.columns(5)
c5.metric(
    "Words" + (" (no emojis)" if emoji_mode == "Excluding emojis" else ""),
    f"{int(view['words'].sum()):,}",
    f"{int(view['emojis'].sum()):,} emojis", delta_color="off",
)
c1.metric("Messages", f"{len(view):,}")
c2.metric("People", len(people))
c3.metric(f"Chat time (gaps < {gap_label})", format_gap(timedelta(seconds=df["chat_secs"].sum())))
busiest = view["day"].value_counts()
c4.metric("Busiest day", busiest.index[0].strftime("%m/%d/%y"), f"{busiest.iloc[0]:,} messages")

# ---------- activity streaks ----------
# A day is "active" if at least one message (from the selected people) was sent that day.
active = pd.DatetimeIndex(sorted(view["day"].unique()))
span_days = (active[-1] - active[0]).days + 1
# Group consecutive days into runs: a new run starts wherever the gap isn't exactly 1 day.
run_id = (active.to_series().diff() != pd.Timedelta(days=1)).cumsum()
runs = active.to_series().groupby(run_id.values).agg(["first", "last", "size"])
best = runs.loc[runs["size"].idxmax()]
# "Now" = the export date: the day of the chat's most recent message
# (a Takeout is a snapshot, it can't know about later days).
as_of = export_time.normalize()
last_run = runs.iloc[-1]
# Still "current" if the last run reaches that day, or the day before (that day may be partial).
current = int(last_run["size"]) if last_run["last"] >= as_of - pd.Timedelta(days=1) else 0


def fmt_run(first, last):
    return f"{first:%m/%d/%y} – {last:%m/%d/%y}" if first != last else f"{first:%m/%d/%y}"


s1, s2, s3, s4, _ = st.columns(5)
s4.metric("Export date", f"{export_time:%m/%d/%y}",
          f"at {export_time:%I:%M %p}".replace(" 0", " "), delta_color="off",
          help="Date of the most recent message in this chat, used as the export date. "
               "Current streak is counted up to this day.")
s1.metric("Days active", f"{len(active):,}",
          f"of {span_days:,} days ({len(active) / span_days:.0%})", delta_color="off",
          help="Days with at least one message, out of every day from the first message to the last.")
s2.metric("Longest streak", f"{int(best['size']):,} day{'s' if best['size'] != 1 else ''}",
          fmt_run(best["first"], best["last"]), delta_color="off",
          help="Most days in a row with at least one message.")
s3.metric("Current streak", f"{current:,} day{'s' if current != 1 else ''}",
          f"since {last_run['first']:%m/%d/%y}" if current else f"last active {active[-1]:%m/%d/%y}",
          delta_color="normal" if current else "off",
          help=f"Days in a row up to the export date ({as_of:%m/%d/%y}). "
               "A Takeout is a snapshot, so days after you downloaded it aren't counted.")

color = alt.Color("person:N", sort=all_people, legend=alt.Legend(title=None, orient="top"))

# ---------- charts ----------

left, right = st.columns(2)

with left:
    st.subheader("Messages per month")
    monthly = view.groupby(["month", "person"]).size().reset_index(name="messages")
    st.altair_chart(
        alt.Chart(monthly).mark_bar().encode(
            x=alt.X("yearmonth(month):O", title=None),
            y=alt.Y("messages:Q", title="Messages"),
            color=color,
            tooltip=[alt.Tooltip("yearmonth(month):T", title="Month"), "person", "messages"],
        ),
        **FULL_WIDTH,
    )

with right:
    st.subheader("Messages per person")
    per_person = view["person"].value_counts().reset_index()
    per_person.columns = ["person", "messages"]
    st.altair_chart(
        alt.Chart(per_person).mark_bar().encode(
            x=alt.X("messages:Q", title="Messages"),
            y=alt.Y("person:N", sort="-x", title=None),
            color=alt.Color("person:N", sort=all_people, legend=None),
            tooltip=["person", "messages"],
        ),
        **FULL_WIDTH,
    )

st.subheader("Average messages per day, by month")
# Messages in the month ÷ days of that month the data covers
# (so a half-covered first/last month isn't dragged down)
first_day, last_day = view["day"].min(), view["day"].max()
avg = view.groupby(["month", "person"]).size().reset_index(name="messages")
def _days_covered(m):
    m_end = m + pd.offsets.MonthEnd(0)
    return (min(m_end, last_day) - max(m, first_day)).days + 1
avg["days"] = avg["month"].map(_days_covered)
avg["per_day"] = (avg["messages"] / avg["days"]).round(1)
avg_totals = avg.groupby("month", as_index=False)["per_day"].sum()
bars = alt.Chart(avg).mark_bar().encode(
    x=alt.X("yearmonth(month):O", title=None),
    y=alt.Y("per_day:Q", title="Messages per day"),
    color=color,
    tooltip=[alt.Tooltip("yearmonth(month):T", title="Month"), "person",
             alt.Tooltip("per_day:Q", title="Avg per day"), alt.Tooltip("days:Q", title="Days counted")],
)
labels = alt.Chart(avg_totals).mark_text(dy=-6, fontSize=11).encode(
    x="yearmonth(month):O", y="per_day:Q", text=alt.Text("per_day:Q", format=".0f"),
)
st.altair_chart(bars + labels, **FULL_WIDTH)

st.subheader(f"Words per month ({emoji_mode.lower()})")
wpm = view.groupby(["month", "person"])["words"].sum().reset_index()
wpm_totals = wpm.groupby("month", as_index=False)["words"].sum()
st.altair_chart(
    alt.Chart(wpm).mark_bar().encode(
        x=alt.X("yearmonth(month):O", title=None),
        y=alt.Y("words:Q", title="Words"),
        color=color,
        tooltip=[alt.Tooltip("yearmonth(month):T", title="Month"), "person",
                 alt.Tooltip("words:Q", title="Words", format=",")],
    )
    + alt.Chart(wpm_totals).mark_text(dy=-6, fontSize=11).encode(
        x="yearmonth(month):O", y="words:Q", text=alt.Text("words:Q", format=","),
    ),
    **FULL_WIDTH,
)
per_person_words = view.groupby("person")["words"].sum().sort_values(ascending=False)
st.caption("Total words: " + " · ".join(f"{p} {n:,}" for p, n in per_person_words.items()))
per_person_emojis = view.groupby("person")["emojis"].sum().sort_values(ascending=False)
st.caption("Emojis sent: " + " · ".join(f"{p} {n:,}" for p, n in per_person_emojis.items()))

st.subheader("Images sent per month")
imgs = view[view["images"] > 0].groupby(["month", "person"])["images"].sum().reset_index()
if imgs.empty:
    st.caption("No images in this chat for the selected dates/people.")
else:
    img_totals = imgs.groupby("month", as_index=False)["images"].sum()
    st.altair_chart(
        alt.Chart(imgs).mark_bar().encode(
            x=alt.X("yearmonth(month):O", title=None),
            y=alt.Y("images:Q", title="Images"),
            color=color,
            tooltip=[alt.Tooltip("yearmonth(month):T", title="Month"), "person", "images"],
        )
        + alt.Chart(img_totals).mark_text(dy=-6, fontSize=11).encode(
            x="yearmonth(month):O", y="images:Q", text="images:Q",
        ),
        **FULL_WIDTH,
    )

st.subheader("Messages per day")
# One total per day; days with no messages count as 0 so the line drops to zero
daily = view.groupby("day").size()
daily = daily.reindex(pd.date_range(daily.index.min(), daily.index.max(), freq="D"), fill_value=0)
daily = daily.rename_axis("day").reset_index(name="messages")
st.altair_chart(
    alt.Chart(daily).mark_area(line=True, opacity=0.3).encode(
        x=alt.X("day:T", title=None),
        y=alt.Y("messages:Q", title="Messages"),
        tooltip=[alt.Tooltip("day:T", title="Day"), "messages"],
    ),
    **FULL_WIDTH,
)

st.subheader(f"Chat time per day (gaps < {gap_label})")
# Sum of gaps under the chosen chat gap each day (same rule as the Chat time numbers above)
ct_day = df[df["person"].isin(people)].copy()
ct_day["day"] = ct_day["local"].dt.normalize()
ct_day = ct_day.groupby("day")["chat_secs"].sum()
ct_day = ct_day.reindex(pd.date_range(daily["day"].min(), daily["day"].max(), freq="D"), fill_value=0)
ct_day = ct_day.rename_axis("day").reset_index(name="chat_secs")
ct_day["hours"] = (ct_day["chat_secs"] / 3600).round(2)
ct_day["chat time"] = ct_day["chat_secs"].map(lambda s: format_gap(timedelta(seconds=s)))
st.altair_chart(
    alt.Chart(ct_day).mark_area(line=True, opacity=0.3).encode(
        x=alt.X("day:T", title=None),
        y=alt.Y("hours:Q", title="Hours"),
        tooltip=[alt.Tooltip("day:T", title="Day"), "chat time"],
    ),
    **FULL_WIDTH,
)

st.subheader("Running total")
measure = st.radio("Count", ["Messages", "Words", "Chat time (hours)"], horizontal=True,
                   label_visibility="collapsed")
src = df[df["person"].isin(people)].copy()  # df (not view) so chat time matches above
src["day"] = src["local"].dt.normalize()
src["value"] = {"Messages": 1, "Words": src["words"], "Chat time (hours)": src["chat_secs"] / 3600}[measure]
all_days = pd.date_range(daily["day"].min(), daily["day"].max(), freq="D")
# day × person table, missing days = 0, then add up over time
per_day = src.pivot_table(index="day", columns="person", values="value", aggfunc="sum", fill_value=0)
running = per_day.reindex(all_days, fill_value=0).cumsum()
running = running[[p for p in all_people if p in running.columns]]
if len(running.columns) > 1:
    running["Total"] = running.sum(axis=1)
run_long = running.rename_axis("day").reset_index().melt("day", var_name="person", value_name="total")
run_long["total"] = run_long["total"].round(1 if measure.startswith("Chat") else 0)
series = list(running.columns)
st.altair_chart(
    alt.Chart(run_long).mark_line().encode(
        x=alt.X("day:T", title=None),
        y=alt.Y("total:Q", title=f"Total {measure.lower()}"),
        color=alt.Color("person:N", sort=series, legend=alt.Legend(title=None, orient="top")),
        strokeDash=alt.condition(alt.datum.person == "Total", alt.value([5, 3]), alt.value([1, 0])),
        tooltip=[alt.Tooltip("day:T", title="Day"), "person", alt.Tooltip("total:Q", title="Total", format=",")],
    ),
    **FULL_WIDTH,
)

left, right = st.columns(2)

with left:
    st.subheader("Time of day")
    hourly = view.groupby(["hour", "person"]).size().reset_index(name="messages")
    st.altair_chart(
        alt.Chart(hourly).mark_bar().encode(
            x=alt.X("hour:O", title="Hour (local)"),
            y=alt.Y("messages:Q", title="Messages"),
            color=color,
            tooltip=["hour", "person", "messages"],
        ),
        **FULL_WIDTH,
    )

with right:
    st.subheader(f"Chat time per month (gaps < {gap_label})")
    ct = df[df["person"].isin(people)].copy()
    ct["month"] = ct["local"].dt.to_period("M").dt.to_timestamp()
    ct = ct.groupby("month")["chat_secs"].sum().reset_index()
    ct["hours"] = (ct["chat_secs"] / 3600).round(1)
    st.altair_chart(
        alt.Chart(ct).mark_bar().encode(
            x=alt.X("yearmonth(month):O", title=None),
            y=alt.Y("hours:Q", title="Hours"),
            tooltip=[alt.Tooltip("yearmonth(month):T", title="Month"), "hours"],
        ),
        **FULL_WIDTH,
    )

st.subheader("When you talk (weekday × hour)")
heat = view.groupby(["weekday", "hour"]).size().reset_index(name="messages")
# Row totals: all messages on each weekday, plus the average for one such day
day_tot = view.groupby("weekday").size().reindex(WEEKDAYS, fill_value=0).rename_axis("weekday").reset_index(name="messages")
span = pd.date_range(view["day"].min(), view["day"].max(), freq="D")
n_days = pd.Series(span.dayofweek).map(lambda d: WEEKDAYS[d]).value_counts()
day_tot["avg"] = (day_tot["messages"] / day_tot["weekday"].map(n_days).fillna(1)).round(0)

# Two heatmaps side by side: hour-by-hour (wide) and the day's total (narrow),
# each with its own colour scale. Same height and same kind of x axis, so the
# weekday rows line up across both.
HEAT_H = 240
y_enc = alt.Y("weekday:O", sort=WEEKDAYS, title=None)

hourly_map = alt.Chart(heat).mark_rect().encode(
    x=alt.X("hour:O", title="Hour (local)", axis=alt.Axis(labelAngle=0)),
    y=y_enc,
    color=alt.Color("messages:Q", scale=alt.Scale(scheme="blues"), title="Messages",
                    legend=alt.Legend(gradientLength=140)),
    tooltip=["weekday", alt.Tooltip("hour:O", title="Hour"), "messages"],
).properties(height=HEAT_H)

day_tot["col"] = "Total"
tot_tip = ["weekday", alt.Tooltip("messages:Q", title="Total", format=","),
           alt.Tooltip("avg:Q", title="Avg per day", format=",")]
tot_base = alt.Chart(day_tot).encode(
    x=alt.X("col:O", title="Day total", axis=alt.Axis(labelAngle=0)),
    y=alt.Y("weekday:O", sort=WEEKDAYS, title=None, axis=None),
    tooltip=tot_tip,
)
total_map = (
    tot_base.mark_rect().encode(
        color=alt.Color("messages:Q", scale=alt.Scale(scheme="blues"), legend=None))
    # dark text on light cells, white text on dark cells
    + tot_base.mark_text(fontSize=11, fontWeight="bold").encode(
        text=alt.Text("messages:Q", format=","),
        # colour scale runs min..max, so the midpoint is where cells turn dark
        color=alt.condition(alt.datum.messages > float(day_tot["messages"].min() + day_tot["messages"].max()) / 2,
                            alt.value("white"), alt.value("black")))
).properties(height=HEAT_H)

hm_col, tot_col = st.columns([9, 1], gap="small")
hm_col.altair_chart(hourly_map, **FULL_WIDTH)
tot_col.altair_chart(total_map, **FULL_WIDTH)

st.subheader(f"Average words per message ({emoji_mode.lower()})")
words = view.groupby("person")["words"].mean().round(1).reset_index()
st.altair_chart(
    alt.Chart(words).mark_bar().encode(
        x=alt.X("words:Q", title="Words"),
        y=alt.Y("person:N", sort="-x", title=None),
        color=alt.Color("person:N", sort=all_people, legend=None),
        tooltip=["person", "words"],
    ),
    **FULL_WIDTH,
)

with st.expander("🔍 Phrase search", expanded=False):
    query = st.text_input(
        "Phrase(s)", placeholder="e.g. lol   or compare several: lol, lmao, bruh",
        help="Separate phrases with commas to compare them.",
    )
    o1, o2 = st.columns(2)
    whole_word = o1.checkbox("Whole words only", value=True,
                             help="On: 'lol' won't match 'lollipop'.")
    match_case = o2.checkbox("Match case", value=False)
    stretch = o1.checkbox("Match stretched words", value=False, key="ph_stretch",
                          help="'hello' also finds 'hellooooo', '😂' counts '😂😂😂' as one, etc.")

    phrases = [p.strip() for p in query.split(",") if p.strip()]
    if phrases:
        flags = 0 if match_case else re.IGNORECASE
        hits = []
        for p in phrases:
            pat = r"\s+".join((stretchy if stretch else re.escape)(w) for w in p.split())
            if whole_word:
                pat = rf"(?<!\w){pat}(?!\w)"  # works even when the phrase starts/ends with punctuation
            n = view["text"].fillna("").str.count(re.compile(pat, flags))
            h = view.loc[n > 0, ["local", "month", "day", "person", "text"]].copy()
            h["phrase"] = p
            h["count"] = n[n > 0]
            hits.append(h)
        hits = pd.concat(hits, ignore_index=True)

        if hits.empty:
            st.info("No matches.")
        else:
            many = len(phrases) > 1
            # Colour by phrase when comparing several, otherwise by person
            group = "phrase" if many else "person"
            gcolor = (alt.Color("phrase:N", sort=phrases, legend=alt.Legend(title=None, orient="top"))
                      if many else color)

            # headline numbers
            cols = st.columns(min(len(phrases), 4) + 1)
            cols[0].metric("Times said", f"{int(hits['count'].sum()):,}")
            for c, p in zip(cols[1:], phrases[:4]):
                c.metric(f"“{p}”", f"{int(hits.loc[hits['phrase'] == p, 'count'].sum()):,}")

            g1, g2 = st.columns(2)
            with g1:
                st.markdown("**By person**")
                bp = hits.groupby(["person", "phrase"])["count"].sum().reset_index()
                st.altair_chart(
                    alt.Chart(bp).mark_bar().encode(
                        x=alt.X("count:Q", title="Times said"),
                        y=alt.Y("person:N", sort="-x", title=None),
                        color=gcolor if many else alt.Color("person:N", sort=all_people, legend=None),
                        tooltip=["person", "phrase", "count"],
                    ),
                    **FULL_WIDTH,
                )
            with g2:
                st.markdown("**By month**")
                bm = hits.groupby(["month", group])["count"].sum().reset_index()
                st.altair_chart(
                    alt.Chart(bm).mark_bar().encode(
                        x=alt.X("yearmonth(month):O", title=None),
                        y=alt.Y("count:Q", title="Times said"),
                        color=gcolor,
                        tooltip=[alt.Tooltip("yearmonth(month):T", title="Month"), group, "count"],
                    ),
                    **FULL_WIDTH,
                )

            st.markdown("**Running total**")
            rt = hits.pivot_table(index="day", columns=group, values="count", aggfunc="sum", fill_value=0)
            rt = rt.reindex(pd.date_range(view["day"].min(), view["day"].max(), freq="D"), fill_value=0).cumsum()
            rt = rt.rename_axis("day").reset_index().melt("day", var_name=group, value_name="total")
            st.altair_chart(
                alt.Chart(rt).mark_line().encode(
                    x=alt.X("day:T", title=None),
                    y=alt.Y("total:Q", title="Times said"),
                    color=gcolor,
                    tooltip=[alt.Tooltip("day:T", title="Day"), group, "total"],
                ),
                **FULL_WIDTH,
            )

            st.markdown(f"**Messages ({len(hits):,})**")
            st.dataframe(
                hits.sort_values("local")[["local", "person", "phrase", "text"]]
                    .rename(columns={"local": "time", "text": "message"}),
                **FULL_WIDTH, hide_index=True,
            )

with st.expander("🔎 Advanced search", expanded=False):
    st.caption("Find words or phrases, even when they're split across several messages in a row. "
               "Results show each match's position in the chat and when it was sent. No graphs.")
    a_query = st.text_input("Search for", key="adv_q",
                            placeholder="e.g.  good night   or   where are you")
    a1, a2, a3 = st.columns([2, 1, 1])
    a_mode = a1.radio("Match", ["Exact phrase", "All of the words", "Any of the words", "Regex"],
                      horizontal=True, key="adv_mode",
                      help="All of the words: every word must appear, in any order. "
                           "Regex: a regular expression, for power users.")
    a_span = a2.number_input("Across up to N messages", 1, 10, 1, key="adv_span",
                             help="1 = inside a single message. 3 = the match can be spread over "
                                  "3 messages in a row (e.g. 'good' … 'night').")
    a_order_ok = a3.checkbox("Whole words only", True, key="adv_whole")
    a_case = a3.checkbox("Match case", False, key="adv_case")
    a_stretch = a3.checkbox("Match stretched words", False, key="adv_stretch",
                            help="'hello' also finds 'hellooooo', '😂' counts '😂😂😂' as one, etc. "
                                 "(not used in Regex mode)")
    b1, b2 = st.columns([3, 1])
    a_people = b1.multiselect("Sent by", all_people, default=all_people,
                              # new key per chat, so switching chats starts with everyone again
                              key="adv_people:" + choice + "|".join(sorted(all_people)),
                              help="The match must include at least one message from these people.")
    a_img = b2.radio("Images", ["Any", "Has images", "No images"], key="adv_img",
                     help="Has images: the match includes a photo, GIF or sticker. "
                          "Leave the search box empty to list every image sent.")
    a_thumbs = b2.checkbox("Show image previews", True, key="adv_thumbs")

    terms = a_query.split() if a_mode in ("All of the words", "Any of the words") else [a_query.strip()]
    terms = [t for t in terms if t]
    images_only = not terms and a_img == "Has images"  # empty search = list all images
    rx = hl_rx = None
    if terms and a_people:
        def word(t):
            # words of a phrase may be separated by any spacing, incl. a message break
            p = r"\s+".join((stretchy if a_stretch else re.escape)(part) for part in t.split())
            return rf"(?<!\w){p}(?!\w)" if a_order_ok else p

        try:
            if a_mode == "Regex":
                pattern = terms[0]
            elif a_mode == "All of the words":
                pattern = r"\A" + "".join(rf"(?=[\s\S]*?{word(t)})" for t in terms)
            elif a_mode == "Any of the words":
                pattern = "|".join(word(t) for t in terms)
            else:
                pattern = word(terms[0])
            flags = 0 if a_case else re.IGNORECASE
            rx = re.compile(pattern, flags)
            hl_rx = re.compile("|".join(word(t) for t in terms) if a_mode == "All of the words" else pattern, flags)
        except re.error as e:
            st.error(f"That regex isn't valid: {e}")
    if a_people and ((terms and rx is not None) or images_only):

        # Work on the chat in order (date range applied, people filter NOT applied,
        # so "messages in a row" really are consecutive in the conversation).
        seq = df[["local", "person", "text", "images", "image_files"]].copy()
        # line breaks inside one message become spaces, so ⏎ only ever means "next message"
        seq["text"] = seq["text"].fillna("").str.replace(r"\s*\n\s*", " ", regex=True)
        seq["pos"] = seq.index + 1
        seq = seq.reset_index(drop=True)
        n = len(seq)
        by_sel = seq["person"].isin(a_people)
        has_img = seq["images"] > 0

        # matched[w][i] = window of w messages starting at i matches.
        # A window counts only if it is the *smallest* one containing the match
        # (neither of its two (w-1)-sized sub-windows already matches).
        matched = {}
        found = []
        win_text = seq["text"]
        win_sel = by_sel
        win_img = has_img
        for w in range(1, 2 if images_only else int(a_span) + 1):
            if w > 1:
                nxt = seq["text"].shift(-(w - 1))
                win_text = win_text + "\n" + nxt.fillna("")
                win_sel = win_sel | by_sel.shift(-(w - 1), fill_value=False)
                win_img = win_img | has_img.shift(-(w - 1), fill_value=False)
            if images_only:
                # every image message, from the chosen senders
                m = has_img & by_sel
            else:
                m = win_text.map(lambda s: bool(rx.search(s)))
            if w > 1:
                m &= seq.index.to_series() <= n - w  # window must fit
            matched[w] = m
            minimal = m.copy()
            if w > 1:
                minimal &= ~matched[w - 1] & ~matched[w - 1].shift(-1, fill_value=False)
            keep = minimal & win_sel
            if a_img == "Has images":
                keep &= win_img
            elif a_img == "No images":
                keep &= ~win_img
            for i in seq.index[keep]:
                found.append((i, w))

        if not found:
            st.info("No matches.")
        else:
            found.sort()
            chat_dir = Path(chats[choice]).parent
            THUMB_CAP = 300  # previews are embedded in the page, so keep it bounded
            # plain lists: much faster than slicing the table once per match
            texts, whens, whos, poss, pics = (
                seq[c].tolist() for c in ("text", "local", "person", "pos", "image_files"))
            rows = []
            for k, (i, w) in enumerate(found, 1):
                j = i + w - 1  # last message of the match
                joined = "\n".join(texts[i:i + w])
                marked = hl_rx.sub(lambda mm: f"【{mm.group(0)}】", joined) if hl_rx else joined
                marked = marked.replace("\n", "  ⏎  ")
                first, last = poss[i], poss[j]
                img_files = [f for fs in pics[i:i + w] for f in fs]
                preview = None
                if a_thumbs and img_files and k <= THUMB_CAP:
                    p = chat_dir / img_files[0]
                    if p.exists():
                        preview = thumb_uri(str(p), p.stat().st_mtime)
                rows.append({
                    "#": k,
                    "Image": preview,
                    "Images": len(img_files),
                    "Position": f"#{first:,}" if w == 1 else f"#{first:,}–{last:,}",
                    "Through chat": f"{first / total_msgs:.0%}",
                    "Date": whens[i].strftime("%a %b %d, %Y"),
                    "Time": whens[i].strftime("%I:%M:%S %p").lstrip("0")
                            + ("" if w == 1 else f" → {whens[j].strftime('%I:%M:%S %p').lstrip('0')}"),
                    "Sent by": " → ".join(whos[i:i + w]),
                    "Messages": marked,
                    "Files": ", ".join(img_files),
                })
            res = pd.DataFrame(rows)
            multi = (res["Position"].str.contains("–")).sum()
            n_img = int(res["Images"].sum())
            if images_only:
                summary = f"**{len(res):,} message{'s' if len(res) != 1 else ''} with images** ({n_img:,} images)"
            else:
                summary = (f"**{len(res):,} match{'es' if len(res) != 1 else ''}**"
                           + (f" ({multi:,} spread over several messages)" if multi else "")
                           + (f" · {n_img:,} images" if n_img else ""))
            st.markdown(
                summary + f" · out of {total_msgs:,} messages in the chat. "
                + ("" if images_only else
                   "Matches are marked like 【this】; ⏎ is where one message ends and the next begins.")
            )
            if a_thumbs and len(res) > THUMB_CAP and n_img:
                st.caption(f"Image previews shown for the first {THUMB_CAP} results.")
            # Hide image columns when nothing in the results has an image
            if not n_img:
                res = res.drop(columns=["Image", "Images", "Files"])
            elif not a_thumbs:
                res = res.drop(columns=["Image"])
            st.dataframe(
                res, hide_index=True, **FULL_WIDTH,
                column_config={
                    "#": st.column_config.NumberColumn(width="small"),
                    "Image": st.column_config.ImageColumn(
                        "Image", width="small", help="Preview of the first image in the match."),
                    "Images": st.column_config.NumberColumn(width="small", help="Images in this match."),
                    "Files": st.column_config.TextColumn(
                        help="File names in the Takeout chat folder, next to messages.json."),
                    "Position": st.column_config.TextColumn(
                        help="Message number in the whole chat (#1 = the very first message)."),
                    "Through chat": st.column_config.TextColumn(
                        help="How far through the whole conversation this is."),
                    "Messages": st.column_config.TextColumn(width="large"),
                },
            )

            # ---- larger image gallery, one tile per image, paged ----
            if a_thumbs and n_img:
                tiles = []
                for k, (i, w) in enumerate(found, 1):
                    for m_i in range(i, i + w):
                        for f in pics[m_i]:
                            tiles.append((k, chat_dir / f, whens[m_i], whos[m_i]))
                tiles = [t for t in tiles if t[1].exists()]
                if not tiles:
                    st.caption("No pictures to show: the image files aren't next to messages.json. "
                               "Upload the chat's folder or a .zip of it to see them.")
                PER_PAGE = 24
                pages = max(1, (len(tiles) - 1) // PER_PAGE + 1)
                g1, g2 = st.columns([3, 1])
                g1.markdown(f"**Image gallery** · {len(tiles):,} images")
                page = g2.number_input(f"Page (of {pages})", 1, pages, 1, key=f"adv_gallery_page:{pages}") if pages > 1 else 1
                grid = st.columns(6)
                for j, (k, p, when, who) in enumerate(tiles[(page - 1) * PER_PAGE: page * PER_PAGE]):
                    with grid[j % 6]:
                        uri = thumb_uri(str(p), p.stat().st_mtime) if p.exists() else None
                        if uri:
                            st.image(uri)
                        else:
                            st.caption(f"(can't preview {p.name})")
                        st.caption(f"#{k} · {when:%m/%d/%y %I:%M %p} · {who.split()[0]}")

@st.cache_data(show_spinner="Preparing export…", max_entries=4, ttl="1h")
def export_bytes(raw: pd.DataFrame, fmt: str) -> bytes:
    """The raw-messages table as CSV / Excel / JSON bytes (cached per filtered table)."""
    if fmt == "csv":
        return raw.to_csv(index=False).encode("utf-8-sig")  # BOM so Excel shows emojis right
    if fmt == "json":
        out = raw.copy()
        out["Date/Time"] = out["Date/Time"].dt.strftime("%Y-%m-%d %H:%M:%S")
        return out.to_json(orient="records", force_ascii=False, indent=1).encode("utf-8")
    # Excel: strip control characters openpyxl refuses, cap at Excel's cell limit
    import io
    out = raw.copy()
    for col in ("Person", "Message", "Image files"):
        out[col] = (out[col].astype(str)
                    .str.replace(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", regex=True)
                    .str.slice(0, 32767))
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        out.to_excel(xw, index=False, sheet_name="Messages")
        ws = xw.sheets["Messages"]
        for letter, width in zip("ABCDEF", (20, 22, 80, 8, 40, 8)):
            ws.column_dimensions[letter].width = width
        ws.freeze_panes = "A2"
    return buf.getvalue()


with st.expander("Raw messages"):
    raw = pd.DataFrame({
        "Date/Time": view["local"].dt.floor("s"),
        "Person": view["person"],
        "Message": view["text"].fillna(""),
        "Images": view["images"],
        "Image files": view["image_files"].map(", ".join),
        "Position": view.index + 1,  # message number in the whole chat
    })
    st.dataframe(raw, **FULL_WIDTH, hide_index=True,
                 column_config={"Date/Time": st.column_config.DatetimeColumn(format="MM/DD/YY h:mm:ss a")})

    st.caption(f"Export the {len(raw):,} messages above (current date range and people filters, "
               f"times in UTC{tz_hours:+g}).")
    safe = re.sub(r"[^\w\- ]+", "", choice.split("  (")[0]).strip().replace(" ", "_") or "chat"
    fname = f"{safe}_{raw['Date/Time'].min():%Y%m%d}-{raw['Date/Time'].max():%Y%m%d}"
    e1, e2, e3, _ = st.columns([1, 1, 1, 3])
    e1.download_button("⬇️ CSV", export_bytes(raw, "csv"), f"{fname}.csv", "text/csv",
                       **FULL_WIDTH)
    e2.download_button("⬇️ JSON", export_bytes(raw, "json"), f"{fname}.json", "application/json",
                       **FULL_WIDTH)
    if e3.toggle("Excel", key="raw_xlsx", help="Turn on to build the .xlsx. Big chats can take up to a minute "
                                           "(about 40 s for 95,000 messages); CSV also opens in Excel."):
        e3.download_button("⬇️ Excel", export_bytes(raw, "xlsx"), f"{fname}.xlsx",
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                           **FULL_WIDTH)
