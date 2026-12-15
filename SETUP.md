```
cd Taskly
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
python main.py
```

On macOS/Linux, replace line 3 with `source venv/bin/activate`.

Before running, copy `.env.example` to your own `.env` and set `DISCORD_TOKEN` to the bot's token.
