# Taskly - a Discord to-do bot. The file reads top to bottom, in these sections:
#
#   Database                  schema, migrations, task queries, access control
#   Deadlines                 parsing, formatting, day/time dropdown values
#   Display helpers           buckets, clipping, single task lines
#   Boards and embeds         grouped_embed and the personal/team boards
#   Sending messages          DMs, channel posts, team board refresh
#   Buttons on alerts         Done / +1 day / Open my board (survive restarts)
#   Interactive board         BoardView and the board update flow
#   Pickers and confirmations choosing tasks, confirming a delete
#   Task form                 the add/edit modal
#   Bot                       client, intents, command sync, persistent views
#   Commands                  the slash commands and their autocompletes
#   Notifications             deadline alerts and daily digests

### Imports ###
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

### Discord Import ###
import discord
from discord import app_commands, ui
from discord.ext import tasks
from dotenv import load_dotenv

### Defines ####
load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
TZ = ZoneInfo(os.getenv("TIMEZONE", "Europe/Athens"))
GUILD_ID = os.getenv("GUILD_ID")    # optional: sync commands instantly to one server
DB_PATH = os.getenv("DB_PATH", "todo.db")
DEFAULT_HOUR = 9                    # morning summary hour unless set otherwise
# Evening reminder for anything still open (0-23). Set EVENING_HOUR=off in .env to disable it.
_evening = os.getenv("EVENING_HOUR", "21").strip().lower()
EVENING_HOUR = int(_evening) if _evening.isdigit() and 0 <= int(_evening) <= 23 else None

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("taskly")

PERSONAL, TEAM = "personal", "team"
BLUE, GREEN, ORANGE, RED = 0x5865F2, 0x2ECC71, 0xE67E22, 0xE74C3C
WEEK = 7 * 86400

# ================================================================ Database
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS tasks (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        scope       TEXT    NOT NULL,            -- 'personal' or 'team'
        guild_id    INTEGER,                     -- team tasks only
        owner_id    INTEGER NOT NULL,            -- who created it
        assignee_id INTEGER,                     -- who it is assigned to (team)
        text        TEXT    NOT NULL,
        deadline    INTEGER,                     -- unix timestamp
        done        INTEGER NOT NULL DEFAULT 0,
        done_by     INTEGER,
        created_at  INTEGER NOT NULL,
        r24         INTEGER NOT NULL DEFAULT 0,  -- 24-hour reminder sent
        r1          INTEGER NOT NULL DEFAULT 0,  -- 1-hour reminder sent
        rover       INTEGER NOT NULL DEFAULT 0   -- overdue alert sent
    );
    CREATE TABLE IF NOT EXISTS guilds (
        guild_id    INTEGER PRIMARY KEY,
        channel_id  INTEGER,
        hour        INTEGER NOT NULL DEFAULT 9,
        last_digest TEXT
    );
    CREATE TABLE IF NOT EXISTS users (
        user_id     INTEGER PRIMARY KEY,
        dm_enabled  INTEGER NOT NULL DEFAULT 1,
        hour        INTEGER NOT NULL DEFAULT 9,
        last_digest TEXT
    );
    """
)


def add_column(table: str, column: str, decl: str) -> None:
    """Upgrade a database from an older version without losing data."""
    if column not in {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


add_column("tasks", "done_at", "INTEGER")
add_column("guilds", "board_channel_id", "INTEGER")
add_column("guilds", "board_message_id", "INTEGER")
add_column("guilds", "last_evening", "TEXT")
add_column("users", "last_evening", "TEXT")
db.commit()

ORDER = "ORDER BY deadline IS NULL, deadline, id"
_KEEP = object()  # "leave this field unchanged"


def today_str() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d")


def ensure_user(user_id: int) -> None:
    """Register a user for personal summaries (the first one arrives the next day)."""
    db.execute(
        "INSERT OR IGNORE INTO users (user_id, hour, last_digest) VALUES (?, ?, ?)",
        (user_id, DEFAULT_HOUR, today_str()),
    )
    db.commit()


def reminder_flags(deadline: Optional[int]) -> tuple[int, int, int]:
    """If the deadline is already close, skip reminders that no longer make sense."""
    if deadline is None:
        return 0, 0, 0
    left = deadline - int(time.time())
    return int(left <= 86400), int(left <= 3600), int(left <= 0)


def fetch_task(task_id: int) -> Optional[sqlite3.Row]:
    return db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()


def can_access(user_id: int, guild_id: Optional[int], t: Optional[sqlite3.Row]) -> bool:
    if t is None:
        return False
    if t["scope"] == PERSONAL:
        return t["owner_id"] == user_id
    # Team list: every member of the server, plus the assignee/creator from their DMs
    return t["guild_id"] == guild_id or user_id in (t["assignee_id"], t["owner_id"])


def get_task(interaction: discord.Interaction, task_id: int) -> Optional[sqlite3.Row]:
    t = fetch_task(task_id)
    return t if can_access(interaction.user.id, interaction.guild_id, t) else None


def open_tasks(scope: str, key: int) -> list:
    col = "owner_id" if scope == PERSONAL else "guild_id"
    return db.execute(f"SELECT * FROM tasks WHERE scope=? AND {col}=? AND done=0 {ORDER}", (scope, key)).fetchall()


def recent_done(scope: str, key: int, limit: int = 10) -> list:
    col = "owner_id" if scope == PERSONAL else "guild_id"
    return db.execute(
        f"SELECT * FROM tasks WHERE scope=? AND {col}=? AND done=1 ORDER BY done_at DESC, id DESC LIMIT ?",
        (scope, key, limit),
    ).fetchall()


def done_this_week(scope: str, key: int) -> int:
    col = "owner_id" if scope == PERSONAL else "guild_id"
    return db.execute(
        f"SELECT COUNT(*) FROM tasks WHERE scope=? AND {col}=? AND done=1 AND done_at>=?",
        (scope, key, int(time.time()) - WEEK),
    ).fetchone()[0]


def assigned_open(user_id: int) -> list:
    return db.execute(
        f"SELECT * FROM tasks WHERE scope='team' AND assignee_id=? AND done=0 {ORDER}", (user_id,)
    ).fetchall()


def create_task(scope, guild_id, owner_id, text, deadline, assignee_id) -> sqlite3.Row:
    cur = db.execute(
        "INSERT INTO tasks (scope, guild_id, owner_id, assignee_id, text, deadline, created_at, r24, r1, rover) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (scope, guild_id if scope == TEAM else None, owner_id, assignee_id, text, deadline,
         int(time.time()), *reminder_flags(deadline)),
    )
    db.commit()
    ensure_user(owner_id)
    if assignee_id:
        ensure_user(assignee_id)
    return fetch_task(cur.lastrowid)


def update_task(task_id: int, *, text=_KEEP, deadline=_KEEP, assignee_id=_KEEP) -> sqlite3.Row:
    if text is not _KEEP:
        db.execute("UPDATE tasks SET text=? WHERE id=?", (text, task_id))
    if deadline is not _KEEP:
        db.execute(
            "UPDATE tasks SET deadline=?, r24=?, r1=?, rover=? WHERE id=?",
            (deadline, *reminder_flags(deadline), task_id),
        )
    if assignee_id is not _KEEP:
        db.execute("UPDATE tasks SET assignee_id=? WHERE id=?", (assignee_id, task_id))
        if assignee_id:
            ensure_user(assignee_id)
    db.commit()
    return fetch_task(task_id)


def complete_tasks(ids: list[int], user_id: int) -> None:
    db.executemany(
        "UPDATE tasks SET done=1, done_by=?, done_at=? WHERE id=? AND done=0",
        [(user_id, int(time.time()), i) for i in ids],
    )
    db.commit()


def delete_tasks(ids: list[int]) -> None:
    db.executemany("DELETE FROM tasks WHERE id=?", [(i,) for i in ids])
    db.commit()


def dm_enabled(user_id: int) -> bool:
    u = db.execute("SELECT dm_enabled FROM users WHERE user_id=?", (user_id,)).fetchone()
    return u is None or bool(u["dm_enabled"])


def guild_row(guild_id: int) -> Optional[sqlite3.Row]:
    return db.execute("SELECT * FROM guilds WHERE guild_id=?", (guild_id,)).fetchone()


# ================================================================ Deadlines
DAY_WORDS = {"today": 0, "tomorrow": 1, "tmr": 1, "σήμερα": 0, "σημερα": 0, "αύριο": 1, "αυριο": 1}


class DeadlineError(ValueError):
    """A deadline problem with a message meant for the user."""


def parse_deadline(raw: str) -> int:
    try:
        return _parse_deadline(raw)
    except DeadlineError:
        raise
    except ValueError:  # e.g. 32/13 or 25:00
        raise DeadlineError("Invalid date or time.") from None


def _parse_deadline(raw: str) -> int:
    """Accepts: '25/12/2026 18:00', '25/12', '25/12 9:30', 'tomorrow', 'today 17:00', 'σήμερα', 'αύριο 13:00', 'κλπ'.
    Day comes before month. Without a time -> 23:59. Returns a unix timestamp."""
    parts = raw.strip().lower().split()
    if not parts or len(parts) > 2:
        raise DeadlineError("Invalid format.")
    now = datetime.now(TZ)

    if parts[0] in DAY_WORDS:
        date = (now + timedelta(days=DAY_WORDS[parts[0]])).date()
    else:
        m = re.fullmatch(r"(\d{1,2})[/.\-](\d{1,2})(?:[/.\-](\d{2}|\d{4}))?", parts[0])
        if not m:
            raise DeadlineError("Invalid date.")
        day, month = int(m.group(1)), int(m.group(2))
        if m.group(3):
            year = int(m.group(3))
            year += 2000 if year < 100 else 0
            date = datetime(year, month, day).date()
        else:
            date = datetime(now.year, month, day).date()
            if date < now.date():
                date = datetime(now.year + 1, month, day).date()

    hour, minute = 23, 59
    if len(parts) == 2:
        m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?", parts[1])
        if not m:
            raise DeadlineError("Invalid time.")
        hour, minute = int(m.group(1)), int(m.group(2) or 0)

    dt = datetime(date.year, date.month, date.day, hour, minute, tzinfo=TZ)
    if dt <= now:
        raise DeadlineError("That deadline is in the past.")
    return int(dt.timestamp())


DEADLINE_HELP = (
    "I couldn't understand that deadline ({err}) Try e.g. `25/12/2026 18:00`, `25/12`, "
    "`tomorrow` or `today 17:00` (day before month)."
)


def deadline_input(ts: int) -> str:
    """The format used to pre-fill the deadline in the edit form."""
    return datetime.fromtimestamp(ts, TZ).strftime("%d/%m/%Y %H:%M")


# ---- Day/time picking from dropdowns (Discord has no calendar component for forms yet)

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DAY_RANGE = 24  # days shown in the day dropdown (+ "No deadline" = 25, Discord's limit)
END_OF_DAY = "23:59"
TIME_VALUES = [END_OF_DAY] + [f"{h:02d}:00" for h in range(6, 24)]


def day_name(d, today) -> str:
    if d == today:
        return "Today"
    if d == today + timedelta(days=1):
        return "Tomorrow"
    return WEEKDAYS[d.weekday()]


def pretty_deadline(ts: int) -> str:
    """e.g. "Tomorrow 18/11 18:00" or "Fri 20/11 09:00"."""
    d = datetime.fromtimestamp(ts, TZ)
    return f"{day_name(d.date(), datetime.now(TZ).date())} {d:%d/%m %H:%M}"


def deadline_suggestions(current: str, allow_clear: bool = False) -> list:
    """Suggestions for the deadline option of /add and /edit."""
    now = datetime.now(TZ)
    out = []
    cur = current.strip()
    if cur:
        try:
            out.append(app_commands.Choice(name=f"✅ {pretty_deadline(parse_deadline(cur))}", value=cur[:100]))
        except ValueError:
            pass
    if allow_clear:
        out.append(app_commands.Choice(name="➖ No deadline", value="-"))
    for offset in range(8):
        day = (now + timedelta(days=offset)).date()
        for hm in ("09:00", "12:00", "18:00", END_OF_DAY):
            h, m = map(int, hm.split(":"))
            dt = datetime(day.year, day.month, day.day, h, m, tzinfo=TZ)
            if dt <= now:
                continue
            name = f"📅 {pretty_deadline(int(dt.timestamp()))}"
            value = f"{day:%d/%m/%Y} {hm}"
            if not cur or cur.lower() in name.lower() or cur in value:
                out.append(app_commands.Choice(name=name, value=value))
    return out[:25]


# ================================================================ Display helpers
BUCKETS = [
    ("overdue", "⚠️", "Overdue"),
    ("today", "🔥", "Today"),
    ("week", "📅", "Next 7 days"),
    ("later", "🗓️", "Later"),
    ("none", "📌", "No deadline"),
]
BUCKET_EMOJI = {key: emoji for key, emoji, _ in BUCKETS}


def bucket(t: sqlite3.Row, now_dt: datetime) -> str:
    if not t["deadline"]:
        return "none"
    d = datetime.fromtimestamp(t["deadline"], TZ)
    if d <= now_dt:
        return "overdue"
    if d.date() == now_dt.date():
        return "today"
    if d.date() <= (now_dt + timedelta(days=7)).date():
        return "week"
    return "later"


def clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def task_line(t: sqlite3.Row, show_assignee: bool = True) -> str:
    line = f"`#{t['id']}` {clip(t['text'], 120)}"
    if t["deadline"]:
        line += f" · <t:{t['deadline']}:R>"
    if show_assignee and t["assignee_id"]:
        line += f" · <@{t['assignee_id']}>"
    return line


def task_card(t: sqlite3.Row) -> str:
    """Detailed view of a single task (confirmations, alerts)."""
    lines = [f"**{t['text']}**"]
    if t["deadline"]:
        lines.append(f"⏰ <t:{t['deadline']}:f> · <t:{t['deadline']}:R>")
    if t["assignee_id"]:
        lines.append(f"👤 <@{t['assignee_id']}>")
    return "\n".join(lines)


def clip_lines(lines: list[str], cap: int) -> str:
    out, size = [], 0
    for i, line in enumerate(lines):
        if size + len(line) + 1 > cap - 25:
            out.append(f"… and {len(lines) - i} more")
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)


def progress_bar(done: int, total: int, width: int = 12) -> str:
    if total == 0:
        return ""
    filled = round(width * done / total)
    return f"`{'█' * filled}{'░' * (width - filled)}` {round(100 * done / total)}%"


# ================================================================ Boards and embeds
def grouped_embed(
    title: str,
    rows: list,
    *,
    show_assignee: bool,
    done_week: Optional[int] = None,
    done_rows: tuple = (),
    cap: int = 1000,
    empty: str = "All clear! 🎉",
) -> discord.Embed:
    now_dt = datetime.now(TZ)
    groups = {key: [] for key, _, _ in BUCKETS}
    for t in rows:
        groups[bucket(t, now_dt)].append(t)
    overdue = len(groups["overdue"])
    color = RED if overdue else ORANGE if groups["today"] else GREEN if not rows else BLUE

    parts = []
    if done_week is not None and (rows or done_week):
        stats = f"Open: **{len(rows)}**"
        if overdue:
            stats += f" · Overdue: **{overdue}**"
        stats += f" · Done (last 7 days): **{done_week}**"
        parts += [stats, progress_bar(done_week, done_week + len(rows))]
    if not rows:
        parts.append(empty)

    e = discord.Embed(title=title, description="\n".join(parts) or None, color=color, timestamp=now_dt)
    for key, emoji, label in BUCKETS:
        if groups[key]:
            lines = [task_line(t, show_assignee) for t in groups[key]]
            e.add_field(name=f"{emoji} {label} · {len(lines)}", value=clip_lines(lines, cap), inline=False)
    if done_rows:
        lines = [f"~~{clip(t['text'], 80)}~~" for t in done_rows]
        e.add_field(name="✅ Recently done", value=clip_lines(lines, cap), inline=False)
    e.set_footer(text="Taskly · updated")
    return e


def personal_board(user_id: int, *, cap: int = 1000, include_done: bool = False) -> discord.Embed:
    return grouped_embed(
        "🔒 My tasks",
        open_tasks(PERSONAL, user_id),
        show_assignee=False,
        done_week=done_this_week(PERSONAL, user_id),
        done_rows=recent_done(PERSONAL, user_id) if include_done else (),
        cap=cap,
        empty="All clear! 🎉 Press **➕ New** or type `/add` to add a task.",
    )


def team_board(guild_id: int, *, cap: int = 1000, include_done: bool = False) -> discord.Embed:
    guild = client.get_guild(guild_id)
    return grouped_embed(
        f"👥 Team tasks · {guild.name}" if guild else "👥 Team tasks",
        open_tasks(TEAM, guild_id),
        show_assignee=True,
        done_week=done_this_week(TEAM, guild_id),
        done_rows=recent_done(TEAM, guild_id) if include_done else (),
        cap=cap,
        empty="All clear! 🎉 Press **➕ New** to add a task for the team.",
    )


def board_for(interaction: discord.Interaction, scope: str) -> discord.Embed:
    return personal_board(interaction.user.id) if scope == PERSONAL else team_board(interaction.guild_id)


def board_key(interaction: discord.Interaction, scope: str) -> int:
    return interaction.user.id if scope == PERSONAL else interaction.guild_id


# ================================================================ Sending messages
async def send_dm(user_id: int, **kwargs) -> None:
    try:
        user = client.get_user(user_id) or await client.fetch_user(user_id)
        await user.send(**kwargs)
    except discord.HTTPException as e:  # e.g. the user has DMs closed
        log.warning("Could not DM %s: %s", user_id, e)


async def send_channel(channel_id: int, **kwargs) -> None:
    try:
        channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
        await channel.send(**kwargs)
    except discord.HTTPException as e:
        log.warning("Could not send to channel %s: %s", channel_id, e)


async def refresh_team_board(guild_id: Optional[int], also: Optional[discord.Message] = None) -> None:
    """Update the public team board (and any other board that was clicked)."""
    if guild_id is None:
        return
    g = guild_row(guild_id)
    targets = []
    if g and g["board_message_id"]:
        targets.append((g["board_channel_id"], g["board_message_id"]))
    if also is not None and not also.flags.ephemeral and not (g and also.id == g["board_message_id"]):
        targets.append((also.channel.id, also.id))
    if not targets:
        return
    embed = team_board(guild_id)
    for channel_id, message_id in targets:
        try:
            channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
            await channel.get_partial_message(message_id).edit(content=None, embed=embed)
        except discord.NotFound:
            if g and message_id == g["board_message_id"]:
                db.execute(
                    "UPDATE guilds SET board_channel_id=NULL, board_message_id=NULL WHERE guild_id=?", (guild_id,)
                )
                db.commit()
        except discord.HTTPException as e:
            log.warning("Could not update board %s: %s", message_id, e)


async def notify_assignment(t: sqlite3.Row, actor: discord.abc.User) -> None:
    """DM the assignee when a task is assigned to them."""
    a = t["assignee_id"]
    if not a or a == actor.id or not dm_enabled(a):
        return
    guild = client.get_guild(t["guild_id"]) if t["guild_id"] else None
    e = discord.Embed(title="📌 A task was assigned to you", description=task_card(t), color=GREEN)
    e.set_footer(text=f"From {actor.display_name}" + (f" · {guild.name}" if guild else "") + f" · #{t['id']}")
    await send_dm(a, embed=e, view=task_actions_view(t))


# ================================================================ Buttons on alerts
def closed_view(label: str, emoji: str) -> ui.View:
    v = ui.View(timeout=None)
    v.add_item(ui.Button(label=clip(label, 80), emoji=emoji, style=discord.ButtonStyle.secondary, disabled=True))
    return v


class DoneButton(ui.DynamicItem[ui.Button], template=r"taskly:done:(?P<id>\d+)"):
    def __init__(self, task_id: int) -> None:
        super().__init__(
            ui.Button(label="Done", emoji="✅", style=discord.ButtonStyle.success, custom_id=f"taskly:done:{task_id}")
        )
        self.task_id = task_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        t = get_task(interaction, self.task_id)
        if t is None:
            await interaction.response.edit_message(view=closed_view("This task no longer exists", "🗑️"))
            return
        if not t["done"]:
            complete_tasks([t["id"]], interaction.user.id)
        await interaction.response.edit_message(view=closed_view(f"Done by {interaction.user.display_name}", "✅"))
        if t["scope"] == TEAM:
            await refresh_team_board(t["guild_id"])


class SnoozeButton(ui.DynamicItem[ui.Button], template=r"taskly:snooze:(?P<id>\d+)"):
    def __init__(self, task_id: int) -> None:
        super().__init__(
            ui.Button(label="+1 day", emoji="⏰", style=discord.ButtonStyle.secondary,
                      custom_id=f"taskly:snooze:{task_id}")
        )
        self.task_id = task_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        t = get_task(interaction, self.task_id)
        if t is None or t["done"]:
            label = "This task no longer exists" if t is None else "Already done"
            await interaction.response.edit_message(view=closed_view(label, "ℹ️"))
            return
        new = max(t["deadline"] or 0, int(time.time())) + 86400
        update_task(t["id"], deadline=new)
        db.execute("UPDATE tasks SET r24=1 WHERE id=?", (t["id"],))  # just snoozed: no new 24-hour alert
        db.commit()
        await interaction.response.edit_message(view=closed_view(f"New deadline: {pretty_deadline(new)}", "⏰"))
        if t["scope"] == TEAM:
            await refresh_team_board(t["guild_id"])


def task_actions_view(t: sqlite3.Row) -> ui.View:
    v = ui.View(timeout=None)
    v.add_item(DoneButton(t["id"]))
    if t["deadline"]:
        v.add_item(SnoozeButton(t["id"]))
    return v


class OpenBoardView(ui.View):
    """Button under the personal summary in DMs."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @ui.button(label="Open my board", emoji="📋", style=discord.ButtonStyle.primary,
               custom_id="taskly:open:personal")
    async def open_board(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.send_message(
            embed=personal_board(interaction.user.id), view=BOARD_VIEWS[PERSONAL], ephemeral=True
        )


# ================================================================ Interactive board
# Personal board: a private (ephemeral) message; changes happen on the same message.
# Team board: a public message in the channel. Pickers open privately, so people don't
# see each other's clicks, and the board updates automatically for everyone.


async def finish(interaction: discord.Interaction, scope: str, note: str,
                 board_msg: Optional[discord.Message]) -> None:
    """Complete an action that started from a picker/confirmation."""
    if scope == PERSONAL:
        await interaction.response.edit_message(
            content=note, embed=personal_board(interaction.user.id), view=BOARD_VIEWS[PERSONAL]
        )
    else:
        await interaction.response.edit_message(content=note, embed=None, view=None, delete_after=10)
        await refresh_team_board(interaction.guild_id, also=board_msg)


async def back_to_board(interaction: discord.Interaction, scope: str) -> None:
    if scope == PERSONAL:
        await interaction.response.edit_message(
            content=None, embed=personal_board(interaction.user.id), view=BOARD_VIEWS[PERSONAL]
        )
    else:
        await interaction.response.edit_message(content="Cancelled.", embed=None, view=None, delete_after=3)


class BoardView(ui.View):
    def __init__(self, scope: str) -> None:
        super().__init__(timeout=None)
        self.scope = scope
        for item in self.children:
            item.custom_id = f"taskly:board:{scope}:{item.custom_id}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.scope == TEAM and interaction.guild_id is None:
            await interaction.response.send_message("The team board only works inside a server.", ephemeral=True)
            return False
        return True

    @ui.button(label="New", emoji="➕", style=discord.ButtonStyle.success, custom_id="add")
    async def add(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.send_modal(TaskModal(self.scope, board_msg=interaction.message))

    @ui.button(label="Complete", emoji="✅", style=discord.ButtonStyle.primary, custom_id="done")
    async def done(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await open_picker(interaction, self.scope, "done")

    @ui.button(label="Edit", emoji="✏️", style=discord.ButtonStyle.secondary, custom_id="edit")
    async def edit(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await open_picker(interaction, self.scope, "edit")

    @ui.button(label="Delete", emoji="🗑️", style=discord.ButtonStyle.secondary, custom_id="delete")
    async def delete(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await open_picker(interaction, self.scope, "delete")

    @ui.button(emoji="🔄", style=discord.ButtonStyle.secondary, custom_id="refresh")
    async def refresh(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.edit_message(content=None, embed=board_for(interaction, self.scope), view=self)


BOARD_VIEWS: dict[str, BoardView] = {}


# ================================================================ Pickers and confirmations
PICKER_TEXT = {
    "done": "Which tasks are done?",
    "edit": "Which task do you want to edit?",
    "delete": "Which tasks do you want to delete?",
}


async def open_picker(interaction: discord.Interaction, scope: str, action: str) -> None:
    rows = open_tasks(scope, board_key(interaction, scope))
    if not rows:
        await interaction.response.send_message("There are no open tasks. 🎉", ephemeral=True)
        return
    view = PickerView(action, scope, rows, interaction.message)
    if scope == PERSONAL:
        # The board stays visible; only the controls underneath change
        await interaction.response.edit_message(view=view)
    else:
        await interaction.response.send_message(f"**{PICKER_TEXT[action]}**", view=view, ephemeral=True)


class PickerView(ui.View):
    def __init__(self, action: str, scope: str, rows: list, board_msg: Optional[discord.Message]) -> None:
        super().__init__(timeout=600)
        self.action, self.scope, self.board_msg = action, scope, board_msg
        now_dt = datetime.now(TZ)
        options = []
        for t in rows[:25]:
            desc = f"Due {pretty_deadline(t['deadline'])}" if t["deadline"] else "No deadline"
            options.append(
                discord.SelectOption(
                    label=clip(f"#{t['id']} {t['text']}", 100),
                    value=str(t["id"]),
                    description=desc,
                    emoji=BUCKET_EMOJI[bucket(t, now_dt)],
                )
            )
        placeholder = PICKER_TEXT[action]
        if len(rows) > 25:
            placeholder = clip(placeholder + " (25 most urgent)", 150)
        multi = action in ("done", "delete")
        self.select = ui.Select(
            placeholder=placeholder, options=options, min_values=1, max_values=len(options) if multi else 1
        )
        self.select.callback = self.on_select
        self.add_item(self.select)
        back = ui.Button(label="Back" if scope == PERSONAL else "Cancel", emoji="↩️",
                         style=discord.ButtonStyle.secondary)
        back.callback = self.on_back
        self.add_item(back)

    async def on_back(self, interaction: discord.Interaction) -> None:
        await back_to_board(interaction, self.scope)

    async def on_select(self, interaction: discord.Interaction) -> None:
        picked = [get_task(interaction, int(v)) for v in self.select.values]
        picked = [t for t in picked if t is not None and not t["done"]]
        if not picked:
            await finish(interaction, self.scope, "The tasks you picked are no longer open.", self.board_msg)
            return

        if self.action == "done":
            complete_tasks([t["id"] for t in picked], interaction.user.id)
            names = ", ".join(f"**{clip(t['text'], 40)}**" for t in picked[:5])
            more = f" and {len(picked) - 5} more" if len(picked) > 5 else ""
            await finish(interaction, self.scope, f"✅ Nice work! Done: {names}{more}", self.board_msg)

        elif self.action == "edit":
            await interaction.response.send_modal(
                TaskModal(self.scope, task=picked[0], board_msg=self.board_msg, from_picker=True)
            )

        elif self.action == "delete":
            e = discord.Embed(
                title="🗑️ Delete this task?" if len(picked) == 1 else f"🗑️ Delete {len(picked)} tasks?",
                description=clip_lines([task_line(t, self.scope == TEAM) for t in picked], 4000)
                + "\n\nThis can't be undone.",
                color=RED,
            )
            await interaction.response.edit_message(
                embed=e, view=ConfirmDeleteView([t["id"] for t in picked], self.scope, self.board_msg)
            )


class ConfirmDeleteView(ui.View):
    def __init__(self, ids: list[int], scope: str, board_msg: Optional[discord.Message]) -> None:
        super().__init__(timeout=300)
        self.ids, self.scope, self.board_msg = ids, scope, board_msg

    @ui.button(label="Delete", emoji="🗑️", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: ui.Button) -> None:
        ids = [i for i in self.ids if get_task(interaction, i) is not None]
        delete_tasks(ids)
        await finish(interaction, self.scope, f"🗑️ Deleted {plural(len(ids), 'task')}.", self.board_msg)

    @ui.button(label="Cancel", emoji="↩️", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await back_to_board(interaction, self.scope)


# ================================================================ Task form
class TaskModal(ui.Modal):
    """Form for a new task or for editing one, with dropdowns for day and time."""

    def __init__(self, scope: str, *, task: Optional[sqlite3.Row] = None,
                 board_msg: Optional[discord.Message] = None, from_picker: bool = False) -> None:
        if task is None:
            title = "➕ New team task" if scope == TEAM else "➕ New task"
        else:
            title = f"✏️ Edit task #{task['id']}"
        super().__init__(title=title, timeout=900)
        self.scope, self.task, self.board_msg, self.from_picker = scope, task, board_msg, from_picker

        self.text = ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=300, required=True,
            placeholder="e.g. Prepare the presentation", default=task["text"] if task else None,
        )
        self.add_item(ui.Label(text="What needs to be done", component=self.text))

        # When editing: pre-fill the dropdowns if the deadline fits, otherwise the text field
        now = datetime.now(TZ)
        self.today = now.date()
        pre_day = pre_time = custom = None
        old = task["deadline"] if task else None
        if old:
            d = datetime.fromtimestamp(old, TZ)
            hm = d.strftime("%H:%M")
            if d > now and (d.date() - self.today).days < DAY_RANGE and hm in TIME_VALUES:
                pre_day, pre_time = d.date().isoformat(), hm
            else:
                custom = deadline_input(old)

        day_options = [discord.SelectOption(label="No deadline", value="none", emoji="➖",
                                            default=task is not None and not old)]
        for offset in range(DAY_RANGE):
            day = self.today + timedelta(days=offset)
            day_options.append(discord.SelectOption(
                label=f"{day_name(day, self.today)} · {day:%d/%m}", value=day.isoformat(), emoji="📅",
                default=day.isoformat() == pre_day,
            ))
        self.day = ui.Select(placeholder="No deadline", options=day_options,
                             min_values=0, max_values=1, required=False)
        self.add_item(ui.Label(text="📅 Day", component=self.day))

        time_options = [discord.SelectOption(
            label="23:59 · end of day" if hm == END_OF_DAY else hm, value=hm, emoji="🕘",
            default=hm == pre_time,
        ) for hm in TIME_VALUES]
        self.time = ui.Select(placeholder="23:59 (end of day)", options=time_options,
                              min_values=0, max_values=1, required=False)
        self.add_item(ui.Label(text="🕘 Time", component=self.time))

        self.custom = ui.TextInput(
            max_length=40, required=False, placeholder="e.g. 25/12 18:45, tomorrow 9:30", default=custom,
        )
        self.add_item(ui.Label(
            text="Or type a date/time",
            description="For a later date or exact minutes (day/month). Overrides the dropdowns.",
            component=self.custom,
        ))

        self.assignee = None
        if scope == TEAM:
            defaults = []
            if task and task["assignee_id"]:
                defaults = [discord.Object(task["assignee_id"], type=discord.User)]
            self.assignee = ui.UserSelect(
                placeholder="Nobody in particular", min_values=0, max_values=1, required=False,
                default_values=defaults,
            )
            self.add_item(ui.Label(text="👤 Assignee", description="Optional. They'll get a notification.",
                                   component=self.assignee))

    def resolve_deadline(self):
        """Returns a timestamp, None (no deadline) or _KEEP (unchanged). Raises ValueError."""
        old = self.task["deadline"] if self.task else None
        raw = (self.custom.value or "").strip()
        if raw:
            if old and raw == deadline_input(old):
                return _KEEP  # unchanged (even if it has already passed)
            return parse_deadline(raw)

        day = self.day.values[0] if self.day.values else None
        hm = self.time.values[0] if self.time.values else None
        if day == "none" or (day is None and hm is None):
            return None
        h, m = map(int, (hm or END_OF_DAY).split(":"))
        now = datetime.now(TZ)
        if day is None:  # time only: today, or tomorrow if it has already passed
            dt = datetime(now.year, now.month, now.day, h, m, tzinfo=TZ)
            if dt <= now:
                dt += timedelta(days=1)
        else:
            d = datetime.fromisoformat(day)
            dt = datetime(d.year, d.month, d.day, h, m, tzinfo=TZ)
            if dt <= now:
                raise DeadlineError(f"{hm or END_OF_DAY} has already passed on that day.")
        ts = int(dt.timestamp())
        return _KEEP if ts == old else ts

    async def on_submit(self, interaction: discord.Interaction) -> None:
        text = self.text.value.strip()
        try:
            deadline = self.resolve_deadline()
        except ValueError as e:
            await interaction.response.send_message(
                f"⚠️ Problem with the deadline: {str(e).rstrip('.')}.\n"
                "Pick another day/time, or type e.g. `25/12 18:45` or `tomorrow 9:30`.\n\n"
                f"Your text, so it isn't lost:\n```{text}```",
                ephemeral=True,
            )
            return

        assignee_id = None
        if self.assignee is not None and self.assignee.values:
            assignee_id = self.assignee.values[0].id

        if self.task is None:
            t = create_task(self.scope, interaction.guild_id, interaction.user.id, text,
                            None if deadline is _KEEP else deadline, assignee_id)
            note = f"➕ Added: **{clip(t['text'], 60)}**"
            if t["assignee_id"]:
                await notify_assignment(t, interaction.user)
        else:
            if get_task(interaction, self.task["id"]) is None:
                await interaction.response.send_message("This task no longer exists.", ephemeral=True)
                return
            changes = {"text": text, "deadline": deadline}
            if self.scope == TEAM:
                changes["assignee_id"] = assignee_id
            t = update_task(self.task["id"], **changes)
            note = f"✏️ Updated: **{clip(t['text'], 60)}**"
            if t["assignee_id"] and t["assignee_id"] != self.task["assignee_id"]:
                await notify_assignment(t, interaction.user)
        if t["deadline"]:
            note += f" · ⏰ <t:{t['deadline']}:f>"

        if self.scope == PERSONAL:
            await interaction.response.edit_message(
                content=note, embed=personal_board(interaction.user.id), view=BOARD_VIEWS[PERSONAL]
            )
        else:
            if self.from_picker:
                await interaction.response.edit_message(content=note, embed=None, view=None, delete_after=10)
            else:
                await interaction.response.send_message(note, ephemeral=True, delete_after=10)
            await refresh_team_board(interaction.guild_id, also=self.board_msg)


# ================================================================ Bot


class TodoBot(discord.Client):
    def __init__(self) -> None:
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self) -> None:
        # Persistent buttons: they keep working after the bot restarts
        for scope in (PERSONAL, TEAM):
            BOARD_VIEWS[scope] = BoardView(scope)
            self.add_view(BOARD_VIEWS[scope])
        self.add_view(OpenBoardView())
        self.add_dynamic_items(DoneButton, SnoozeButton)

        if GUILD_ID:
            guild = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        reminder_loop.start()

    async def on_ready(self) -> None:
        log.info("Logged in as %s", self.user)
        await self.change_presence(activity=discord.Game("Taskly - (Slogan)"))


client = TodoBot()

# ================================================================ Commands
LIST_CHOICES = [
    app_commands.Choice(name="Personal (only me)", value=PERSONAL),
    app_commands.Choice(name="Team (shared)", value=TEAM),
]
NOT_FOUND = "I couldn't find a task with that ID in your lists."
TEAM_ONLY_IN_SERVER = "The team list only works inside a server."

# ---- /help. Discord caps a field value at 1024 chars, so keep every group short.
HELP_INTRO = (
    "Taskly keeps two to-do lists: a **personal** one only you can see, and a **team** one shared by "
    "everyone in the server. Add a task, give it a deadline, and Taskly reminds you before it is due — "
    "in the team channel for team tasks, by DM for personal ones."
)
HELP_GROUPS = [
    ("📋 Tasks", [
        ("/add", "Add a task. You can give it a deadline and an assignee; picking an assignee makes it a team task."),
        ("/tasks", "List open tasks grouped by deadline. Can be limited to one list, or include what you finished recently."),
        ("/panel", "Open the board with buttons — New, Complete, Edit, Delete and refresh, with no typing."),
        ("/done", "Mark a task finished. Pick it from the suggestions or type its ID."),
        ("/edit", "Change a task's text, deadline or assignee. Pass `-` as the deadline to remove it."),
        ("/delete", "Delete a task for good, after a confirmation step."),
    ]),
    ("⚙️ Settings", [
        ("/setup", "Pick the channel and morning hour for team notifications. Server managers only."),
        ("/reminders", "Turn your DM notifications on or off and set the hour of your personal summary."),
        ("/help", "This message."),
    ]),
]


async def task_autocomplete(interaction: discord.Interaction, current: str):
    rows = db.execute(
        "SELECT id, text, scope FROM tasks WHERE done=0 AND "
        "((scope='personal' AND owner_id=?) OR (scope='team' AND guild_id=?)) ORDER BY id DESC",
        (interaction.user.id, interaction.guild_id),
    ).fetchall()
    out = []
    for r in rows:
        label = clip(f"#{r['id']} [{'personal' if r['scope'] == PERSONAL else 'team'}] {r['text']}", 100)
        if current.lower() in label.lower():
            out.append(app_commands.Choice(name=label, value=r["id"]))
    return out[:25]


async def add_deadline_autocomplete(interaction: discord.Interaction, current: str):
    return deadline_suggestions(current)


async def edit_deadline_autocomplete(interaction: discord.Interaction, current: str):
    return deadline_suggestions(current, allow_clear=True)


@client.tree.command(name="panel", description="Open the interactive board with buttons")
@app_commands.describe(list="Personal (only you see it) or team (posted in this channel)")
@app_commands.choices(list=LIST_CHOICES)
async def panel(interaction: discord.Interaction, list: Optional[app_commands.Choice[str]] = None):
    scope = list.value if list else PERSONAL
    if scope == PERSONAL:
        ensure_user(interaction.user.id)
        await interaction.response.send_message(
            embed=personal_board(interaction.user.id), view=BOARD_VIEWS[PERSONAL], ephemeral=True
        )
        return

    if interaction.guild is None:
        await interaction.response.send_message("The team board only works inside a server.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        msg = await interaction.channel.send(embed=team_board(interaction.guild_id), view=BOARD_VIEWS[TEAM])
    except discord.HTTPException:
        await interaction.followup.send(
            "I can't post in this channel. Give me the **Send Messages** and **Embed Links** "
            "permissions, or try another channel.",
            ephemeral=True,
        )
        return

    old = guild_row(interaction.guild_id)
    db.execute(
        "INSERT INTO guilds (guild_id, board_channel_id, board_message_id) VALUES (?,?,?) "
        "ON CONFLICT(guild_id) DO UPDATE SET board_channel_id=excluded.board_channel_id, "
        "board_message_id=excluded.board_message_id",
        (interaction.guild_id, msg.channel.id, msg.id),
    )
    db.commit()
    if old and old["board_message_id"] and old["board_message_id"] != msg.id:
        try:  # the old board is replaced by the new one
            channel = client.get_channel(old["board_channel_id"]) or await client.fetch_channel(old["board_channel_id"])
            await channel.get_partial_message(old["board_message_id"]).delete()
        except discord.HTTPException:
            pass
    await interaction.followup.send(
        "📌 The team board is posted and will update automatically. Consider pinning it (Pin Message).",
        ephemeral=True,
    )


@client.tree.command(name="add", description="Add a task to your personal list or the team list")
@app_commands.describe(
    text="What needs to be done",
    list="Which list (default: personal)",
    deadline="Optional: pick a suggestion or type e.g. 25/12 18:00, tomorrow",
    assignee="Optional: who it's assigned to (team list only)",
)
@app_commands.choices(list=LIST_CHOICES)
@app_commands.autocomplete(deadline=add_deadline_autocomplete)
async def add(
    interaction: discord.Interaction,
    text: app_commands.Range[str, 1, 300],
    list: Optional[app_commands.Choice[str]] = None,
    deadline: Optional[str] = None,
    assignee: Optional[discord.Member] = None,
):
    scope = list.value if list else (TEAM if assignee else PERSONAL)
    if scope == TEAM and interaction.guild_id is None:
        return await interaction.response.send_message(TEAM_ONLY_IN_SERVER, ephemeral=True)
    if scope == PERSONAL and assignee:
        return await interaction.response.send_message("Only team tasks can be assigned.", ephemeral=True)
    ts = None
    if deadline:
        try:
            ts = parse_deadline(deadline)
        except ValueError as e:
            return await interaction.response.send_message(DEADLINE_HELP.format(err=e), ephemeral=True)

    t = create_task(scope, interaction.guild_id, interaction.user.id, text, ts, assignee.id if assignee else None)
    if scope == TEAM:
        e = discord.Embed(description=task_card(t), color=GREEN)
        e.set_author(name=f"{interaction.user.display_name} added to the team list",
                     icon_url=interaction.user.display_avatar.url)
        e.set_footer(text=f"#{t['id']}")
        await interaction.response.send_message(embed=e)
        await notify_assignment(t, interaction.user)
        await refresh_team_board(interaction.guild_id)
    else:
        e = discord.Embed(title="➕ Added to your personal list", description=task_card(t), color=BLUE)
        e.set_footer(text=f"#{t['id']}")
        await interaction.response.send_message(embed=e, ephemeral=True)


@client.tree.command(name="tasks", description="See your tasks and the team's")
@app_commands.describe(list="Which list (default: both)", include_done="Also show recently completed tasks")
@app_commands.choices(list=LIST_CHOICES)
async def tasks_cmd(
    interaction: discord.Interaction,
    list: Optional[app_commands.Choice[str]] = None,
    include_done: bool = False,
):
    scope = list.value if list else None
    embeds = []
    if scope in (None, PERSONAL):
        embeds.append(personal_board(interaction.user.id, cap=500, include_done=include_done))
    if scope in (None, TEAM) and interaction.guild_id:
        embeds.append(team_board(interaction.guild_id, cap=500, include_done=include_done))
    if not embeds:
        return await interaction.response.send_message(TEAM_ONLY_IN_SERVER, ephemeral=True)
    # Only the team list on its own is shown publicly; anything with personal tasks stays private.
    await interaction.response.send_message(embeds=embeds, ephemeral=scope != TEAM)


@client.tree.command(name="done", description="Mark a task as done")
@app_commands.describe(task="The task (pick from the list or type its ID)")
@app_commands.autocomplete(task=task_autocomplete)
async def done(interaction: discord.Interaction, task: int):
    t = get_task(interaction, task)
    if t is None:
        return await interaction.response.send_message(NOT_FOUND, ephemeral=True)
    if t["done"]:
        return await interaction.response.send_message("That task is already done.", ephemeral=True)
    complete_tasks([task], interaction.user.id)
    if t["scope"] == TEAM:
        await interaction.response.send_message(f"✅ {interaction.user.mention} completed: **{t['text']}**")
        await refresh_team_board(t["guild_id"])
    else:
        await interaction.response.send_message(f"✅ Nice work! Done: **{t['text']}**", ephemeral=True)


@client.tree.command(name="delete", description="Delete a task")
@app_commands.describe(task="The task (pick from the list or type its ID)")
@app_commands.autocomplete(task=task_autocomplete)
async def delete(interaction: discord.Interaction, task: int):
    t = get_task(interaction, task)
    if t is None:
        return await interaction.response.send_message(NOT_FOUND, ephemeral=True)
    delete_tasks([task])
    if t["scope"] == TEAM:
        await interaction.response.send_message(
            f"🗑️ {interaction.user.mention} deleted from the team list: **{t['text']}**"
        )
        await refresh_team_board(t["guild_id"])
    else:
        await interaction.response.send_message(f"🗑️ Deleted: **{t['text']}**", ephemeral=True)


@client.tree.command(name="edit", description="Change a task's text, deadline or assignee")
@app_commands.describe(
    task="The task (pick from the list or type its ID)",
    text="New text",
    deadline="New deadline: pick a suggestion or type one (- to remove it)",
    assignee="New assignee (team list only)",
)
@app_commands.autocomplete(task=task_autocomplete, deadline=edit_deadline_autocomplete)
async def edit(
    interaction: discord.Interaction,
    task: int,
    text: Optional[app_commands.Range[str, 1, 300]] = None,
    deadline: Optional[str] = None,
    assignee: Optional[discord.Member] = None,
):
    t = get_task(interaction, task)
    if t is None:
        return await interaction.response.send_message(NOT_FOUND, ephemeral=True)
    if text is None and deadline is None and assignee is None:
        return await interaction.response.send_message("You didn't give me anything to change.", ephemeral=True)
    if assignee and t["scope"] == PERSONAL:
        return await interaction.response.send_message("Only team tasks can be assigned.", ephemeral=True)

    changes = {}
    if text is not None:
        changes["text"] = text
    if deadline is not None:
        if deadline.strip().lower() in ("-", "none", "no"):
            changes["deadline"] = None
        else:
            try:
                changes["deadline"] = parse_deadline(deadline)
            except ValueError as e:
                return await interaction.response.send_message(DEADLINE_HELP.format(err=e), ephemeral=True)
    if assignee is not None:
        changes["assignee_id"] = assignee.id
    new = update_task(task, **changes)

    e = discord.Embed(title="✏️ Updated", description=task_card(new), color=BLUE)
    e.set_footer(text=f"#{new['id']}")
    if new["scope"] == TEAM:
        e.set_author(name=interaction.user.display_name, icon_url=interaction.user.display_avatar.url)
        await interaction.response.send_message(embed=e)
        if assignee is not None and assignee.id != t["assignee_id"]:
            await notify_assignment(new, interaction.user)
        await refresh_team_board(new["guild_id"])
    else:
        await interaction.response.send_message(embed=e, ephemeral=True)


@client.tree.command(name="setup", description="Set the channel and time for team notifications")
@app_commands.describe(channel="Channel for notifications", hour="Hour of the morning summary (0-23)")
@app_commands.default_permissions(manage_guild=True)
@app_commands.guild_only()
async def setup(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    hour: app_commands.Range[int, 0, 23] = DEFAULT_HOUR,
):
    perms = channel.permissions_for(interaction.guild.me)
    if not (perms.send_messages and perms.embed_links):
        return await interaction.response.send_message(
            f"I'm not allowed to send messages/embeds in {channel.mention}.", ephemeral=True
        )
    db.execute(
        "INSERT INTO guilds (guild_id, channel_id, hour) VALUES (?,?,?) "
        "ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id, hour=excluded.hour",
        (interaction.guild_id, channel.id, hour),
    )
    db.commit()
    evening = f" and an evening reminder at {EVENING_HOUR:02d}:00" if EVENING_HOUR is not None else ""
    await interaction.response.send_message(
        f"👍 Team notifications will go to {channel.mention}, with a morning summary at "
        f"{hour:02d}:00{evening} ({TZ.key}).\n"
        f"For a permanent board with buttons, type `/panel list:Team (shared)` in the channel you want.",
        ephemeral=True,
    )


@client.tree.command(name="reminders", description="Set up your personal notifications (DMs)")
@app_commands.describe(enabled="Receive notifications by DM", hour="Hour of the morning summary (0-23)")
async def reminders(
    interaction: discord.Interaction,
    enabled: Optional[bool] = None,
    hour: Optional[app_commands.Range[int, 0, 23]] = None,
):
    ensure_user(interaction.user.id)
    if enabled is not None:
        db.execute("UPDATE users SET dm_enabled=? WHERE user_id=?", (int(enabled), interaction.user.id))
    if hour is not None:
        db.execute("UPDATE users SET hour=? WHERE user_id=?", (hour, interaction.user.id))
    db.commit()
    u = db.execute("SELECT * FROM users WHERE user_id=?", (interaction.user.id,)).fetchone()
    state = "on" if u["dm_enabled"] else "off"
    await interaction.response.send_message(
        f"🔔 Personal notifications: **{state}** · morning summary at {u['hour']:02d}:00 ({TZ.key}).",
        ephemeral=True,
    )


@client.tree.command(name="help", description="How Taskly works, and what every command does")
@app_commands.describe(public="Post it in the channel for everyone (default: only you see it)")
async def help_cmd(interaction: discord.Interaction, public: Optional[bool] = False):
    e = discord.Embed(title="🗒️ Taskly — help", description=HELP_INTRO, color=BLUE)
    for group, entries in HELP_GROUPS:
        e.add_field(
            name=group,
            value=clip_lines([f"**{cmd}** — {what}" for cmd, what in entries], 1024),
            inline=False,
        )
    e.add_field(
        name="⏰ Deadlines",
        value="Day comes before month: `25/12/2026 18:00`, `25/12`, `25/12 9:30`. Day words work too — "
              "`today 17:00`, `tomorrow`, `tmr`, `σήμερα`, `αύριο`. Without a time a deadline means 23:59, "
              "and a date with no year rolls forward to the next one.",
        inline=False,
    )
    evening = f" and an evening nudge at {EVENING_HOUR:02d}:00" if EVENING_HOUR is not None else ""
    e.add_field(
        name="🔔 Reminders",
        value=f"Taskly alerts you 24 hours before a deadline, 1 hour before, and once it has passed — every "
              f"alert carries a **Done** button, plus **+1 day** to push the deadline back. It also sends a "
              f"morning summary{evening}. "
              f"Team alerts go to the channel set with `/setup`; personal ones arrive by DM once you enable "
              f"them with `/reminders`.",
        inline=False,
    )
    e.set_footer(text=f"All times are in {TZ.key}.")
    await interaction.response.send_message(embed=e, ephemeral=not public)


# ================================================================ Notifications

ALERTS = {
    "24h": ("⏰ Due in less than 24 hours", ORANGE),
    "1h": ("🔥 Due in less than 1 hour", ORANGE),
    "over": ("⚠️ Deadline passed", RED),
}


async def deadline_alerts() -> None:
    now = int(time.time())
    rows = db.execute(
        "SELECT * FROM tasks WHERE done=0 AND deadline IS NOT NULL AND rover=0 AND deadline<=?",
        (now + 86400,),
    ).fetchall()
    touched_guilds = set()
    for t in rows:
        left = t["deadline"] - now
        if left <= 0:
            kind, flags = "over", (1, 1, 1)
        elif left <= 3600 and not t["r1"]:
            kind, flags = "1h", (1, 1, 0)
        elif not t["r24"]:
            kind, flags = "24h", (1, 0, 0)
        else:
            continue
        db.execute("UPDATE tasks SET r24=?, r1=?, rover=? WHERE id=?", (*flags, t["id"]))
        db.commit()

        title, color = ALERTS[kind]
        embed = discord.Embed(title=title, description=task_card(t), color=color)
        if t["scope"] == PERSONAL:
            if dm_enabled(t["owner_id"]):
                embed.set_footer(text=f"Personal list · #{t['id']}")
                await send_dm(t["owner_id"], embed=embed, view=task_actions_view(t))
        else:
            touched_guilds.add(t["guild_id"])
            g = guild_row(t["guild_id"])
            if g and g["channel_id"]:
                embed.set_footer(text=f"Team list · #{t['id']}")
                mention = f"<@{t['assignee_id']}>" if t["assignee_id"] else None
                await send_channel(g["channel_id"], content=mention, embed=embed, view=task_actions_view(t))
    for guild_id in touched_guilds:  # e.g. a task just moved to "Overdue"
        await refresh_team_board(guild_id)


# Daily summaries: (column "sent today", hour or None = the user's/server's hour, title)
MORNING = ("last_digest", None, "☀️ Good morning! Your open tasks")
EVENING = ("last_evening", EVENING_HOUR, "🔔 Reminder! You still have open tasks")


def digest_due(row: sqlite3.Row, slot: tuple, now: datetime, today: str) -> Optional[bool]:
    """None: not yet · True: send now · False: its time has passed (the evening one replaces it)."""
    column, fixed_hour, _ = slot
    hour = row["hour"] if fixed_hour is None else fixed_hour
    if row[column] == today or now.hour < hour:
        return None
    if slot is MORNING and EVENING_HOUR is not None and hour < EVENING_HOUR <= now.hour:
        return False  # the bot started late: send only the evening one, not both at once
    return True


async def daily_digests() -> None:
    now = datetime.now(TZ)
    today = now.strftime("%Y-%m-%d")
    slots = [MORNING] + ([EVENING] if EVENING_HOUR is not None else [])

    for slot in slots:
        column, _, title = slot

        # Team summary in each server's channel
        for g in db.execute("SELECT * FROM guilds WHERE channel_id IS NOT NULL").fetchall():
            due = digest_due(g, slot, now, today)
            if due is None:
                continue
            db.execute(f"UPDATE guilds SET {column}=? WHERE guild_id=?", (today, g["guild_id"]))
            db.commit()
            if due and open_tasks(TEAM, g["guild_id"]):
                embed = team_board(g["guild_id"])
                embed.title = f"{title} · team"
                await send_channel(g["channel_id"], embed=embed)
            if slot is MORNING:
                await refresh_team_board(g["guild_id"])  # new day: "Today" / "Overdue" change

        # Personal summary by DM: personal tasks + team tasks assigned to the user
        for u in db.execute("SELECT * FROM users WHERE dm_enabled=1").fetchall():
            due = digest_due(u, slot, now, today)
            if due is None:
                continue
            db.execute(f"UPDATE users SET {column}=? WHERE user_id=?", (today, u["user_id"]))
            db.commit()
            if not due:
                continue
            embeds = []
            if open_tasks(PERSONAL, u["user_id"]):
                e = personal_board(u["user_id"], cap=500)
                e.title = title
                embeds.append(e)
            assigned = assigned_open(u["user_id"])
            if assigned:
                embeds.append(grouped_embed("👥 Assigned to you", assigned, show_assignee=False, cap=500))
                if not embeds[0].title.startswith(title):
                    embeds[0].title = f"{title} · 👥 Assigned to you"
            if embeds:
                await send_dm(u["user_id"], embeds=embeds, view=OpenBoardView())


@tasks.loop(minutes=1)
async def reminder_loop() -> None:
    try:
        await deadline_alerts()
        await daily_digests()
    except Exception:
        log.exception("Error while sending notifications")


@reminder_loop.before_loop
async def before_reminder_loop() -> None:
    await client.wait_until_ready()


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN is missing (see .env.example).")
    client.run(TOKEN, log_handler=None)
