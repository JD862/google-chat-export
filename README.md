# Chat Charts

Tools for exploring a **Google Chat Takeout** export.

## `msg_json_conv.py` — JSON → Excel

Converts a chat's `messages.json` (DM or Space) into an `.xlsx` with:

- Date/Time (Pacific), time since previous message, person, message, quoted message
- Total "chat time" (sum of gaps under 3 minutes)
- Message count per person
- A **Monthly** sheet with message counts per person

```powershell
python msg_json_conv.py "path\to\Groups\DM xxxx"
```

## `chat_dashboard.py` — interactive charts

A Streamlit dashboard for any chat in the Takeout `Groups` folder:

- Messages / words / images per month, messages per person, daily activity
- Chat time per day and month (adjustable gap)
- Running totals, weekday × hour heatmap with day totals
- Word counts with or without emojis
- **Phrase search** with charts
- **Advanced search**: phrases split across several messages, filter by sender,
  stretched words (`hello` → `hellooooo`), shows position and date of each match

```powershell
pip install -r requirements.txt
python -m streamlit run chat_dashboard.py
```

Then set the Takeout `Groups` folder path in the sidebar, or switch to **Upload**.

### On Streamlit Community Cloud

1. At [share.streamlit.io](https://share.streamlit.io), create an app from this repo:
   branch `main`, main file `chat_dashboard.py`, any Python from 3.10 to 3.14.
2. Open the app and upload a chat's `messages.json`. To include pictures, upload that one
   chat's folder, or a `.zip` of it (200 MB at most). Folders with hundreds of MB of
   pictures may be too much for the hosted app's memory.

The hosted app is upload only. Uploads go to a temporary folder for that browser session.
They do leave your computer, so keep the app private if you use it for real chats.

> Chat exports (`*.json`, `*.xlsx`) are git-ignored so personal messages are never committed.
