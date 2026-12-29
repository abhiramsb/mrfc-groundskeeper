"""Pro Clubs session scheduler for Discord."""

from __future__ import annotations

import logging
import os
import time as _time
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo, available_timezones

import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

from db import DB
from formations import FORMATIONS
from timeparse import to_timestamp

load_dotenv()
log = logging.getLogger("proclubs")
logging.basicConfig(level=logging.INFO)

TOKEN = os.environ["DISCORD_TOKEN"]
DB_PATH = os.getenv("DB_PATH", "proclubs.db")
DEV_GUILD_ID = os.getenv("DEV_GUILD_ID")  # optional: instant command sync to one server
REMIND_MINUTES = int(os.getenv("REMIND_MINUTES", "15"))
# Optional access control. When unset, behaviour is unchanged (anyone can create sessions anywhere).
CAPTAIN_ROLE_ID = int(os.getenv("CAPTAIN_ROLE_ID", "0") or 0)        # role allowed to create/manage sessions
SESSIONS_CHANNEL_ID = int(os.getenv("SESSIONS_CHANNEL_ID", "0") or 0)  # only channel where /game create works
CLUB_NAME = os.getenv("CLUB_NAME", "MRFC Academy")          # exact in-game club name
CLUB_ALSO = os.getenv("CLUB_ALSO", "Millennial UTD")       # our second club, "" to hide
CLUB_LANGUAGE = os.getenv("CLUB_LANGUAGE", "English only")
CLUB_REGION = os.getenv("CLUB_REGION", "Southern Asia 1")   # matchmaking region
CLUB_EXTRA = os.getenv("CLUB_EXTRA", "").strip()            # optional extra line for /club (e.g. platform note)
# Who gets pinged when a session is created: the role named SESSION_PING_ROLE_NAME (default "Football Club").
# SESSION_PING_ROLE_ID overrides the name lookup; SESSION_PING_ROLE_ID=none turns the ping off.
SESSION_PING_ROLE_NAME = os.getenv("SESSION_PING_ROLE_NAME", "Football Club").strip()
_ping_raw = os.getenv("SESSION_PING_ROLE_ID", "").strip().lower()
SESSION_PING_OFF = _ping_raw in ("none", "off", "0")
SESSION_PING_ROLE_ID = int(_ping_raw) if _ping_raw.isdigit() and not SESSION_PING_OFF else 0
CLOSE_AFTER_HOURS = 3
REMIND_LABELS = {
    "channel": "ping in channel",
    "dm": "DM to each player",
    "both": "channel ping + DM",
    "none": "off",
}

db = DB(DB_PATH)
ALL_TZ = sorted(available_timezones())


# --------------------------------------------------------------------------
# Message rendering
# --------------------------------------------------------------------------
STATUS_LABEL = {"yes": "Yes", "maybe": "Maybe", "no": "No"}


def _roll(rows, limit: int = 40) -> str:
    """Names for one roll-call column (Discord caps a field at 1024 chars)."""
    names = [discord.utils.escape_markdown(r["name"]) for r in rows]
    text = "\n".join(f"• {n}" for n in names[:limit])
    if len(names) > limit:
        text += f"\n…and {len(names) - limit} more"
    return text or "—"


def build_message(session) -> discord.Embed:
    sid = session["id"]
    rsvps = db.rsvps(sid)
    yes = [r for r in rsvps if r["status"] == "yes"]
    maybe = [r for r in rsvps if r["status"] == "maybe"]
    no = [r for r in rsvps if r["status"] == "no"]

    status = session["status"]
    color = {"open": 0x2ECC71, "closed": 0x95A5A6, "cancelled": 0xE74C3C}[status]
    title = session["title"]
    if status == "cancelled":
        title = f"❌ CANCELLED — {title}"
    elif status == "closed":
        title = f"🏁 {title}"
    else:
        title = f"⚽ {title}"

    ts = session["start_ts"]
    embed = discord.Embed(title=title, color=color)
    lines = [f"🗓️ <t:{ts}:F>", f"⏳ <t:{ts}:R>"]
    info = f"Host <@{session['creator_id']}>"
    if session["formation"]:
        info = f"📋 Formation **{session['formation']}** · " + info
    else:
        info = "👤 " + info
    lines.append(info)
    lines.append(f"🔔 Reminder {REMIND_MINUTES} min before: {REMIND_LABELS.get(session['remind_mode'], 'ping in channel')}")
    lines.append(f"\n**✅ {len(yes)} Yes  ·  ❓ {len(maybe)} Maybe  ·  ❌ {len(no)} No**")
    embed.description = "\n".join(lines)
    embed.add_field(name=f"✅ Yes ({len(yes)})", value=_roll(yes), inline=True)
    embed.add_field(name=f"❓ Maybe ({len(maybe)})", value=_roll(maybe), inline=True)
    embed.add_field(name=f"❌ No ({len(no)})", value=_roll(no), inline=True)
    embed.set_footer(text=f"Session #{sid} · tap Yes, Maybe or No below to RSVP")
    return embed


async def refresh_message(client: discord.Client, session_id: int, *, interaction: discord.Interaction | None = None):
    session = db.get_session(session_id)
    embed = build_message(session)
    view = SessionView(session_id) if session["status"] == "open" else None
    # attachments=[] also strips the old pitch image from messages posted before this change
    if interaction is not None:
        await interaction.edit_original_response(embed=embed, attachments=[], view=view)
        return
    channel = client.get_channel(session["channel_id"]) or await client.fetch_channel(session["channel_id"])
    msg = channel.get_partial_message(session["message_id"])
    await msg.edit(embed=embed, attachments=[], view=view)


# --------------------------------------------------------------------------
# RSVP UI (persistent: custom_ids carry the session id, so buttons keep
# working after a bot restart)
# --------------------------------------------------------------------------
class SessionView(discord.ui.View):
    def __init__(self, session_id: int):
        super().__init__(timeout=None)
        self.session_id = session_id
        for label, style, key, emoji in (
            ("Yes", discord.ButtonStyle.success, "yes", "✅"),
            ("Maybe", discord.ButtonStyle.primary, "maybe", "❓"),
            ("No", discord.ButtonStyle.danger, "no", "❌"),
            ("Clear my RSVP", discord.ButtonStyle.secondary, "clear", "↩️"),
        ):
            self.add_item(self._button(label, style, key, emoji))

    def _button(self, label, style, key, emoji):
        btn = discord.ui.Button(label=label, style=style, emoji=emoji, custom_id=f"pc:{self.session_id}:{key}")

        async def cb(interaction: discord.Interaction, key=key):
            session = db.get_session(self.session_id)
            if not session or session["status"] != "open":
                return await interaction.response.send_message("This session is closed.", ephemeral=True)
            if key == "clear":
                db.clear_user(self.session_id, interaction.user.id)
            else:
                db.set_status_for_user(self.session_id, interaction.user.id, interaction.user.display_name, key)
            await interaction.response.defer()
            await refresh_message(interaction.client, self.session_id, interaction=interaction)

        btn.callback = cb
        return btn


# --------------------------------------------------------------------------
# Bot + commands
# --------------------------------------------------------------------------
class ProClubsBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        # re-register views for sessions that are still open
        for s in db.open_sessions():
            if s["message_id"]:
                self.add_view(SessionView(s["id"]), message_id=s["message_id"])
        if DEV_GUILD_ID:
            # dev mode: commands live in ONE server only, so wipe the global copy
            guild = discord.Object(id=int(DEV_GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            self.tree.clear_commands(guild=None)
            await self.tree.sync()
        else:
            await self.tree.sync()
        self.housekeeping.start()

    async def on_ready(self):
        log.info("Logged in as %s (%s)", self.user, self.user.id)
        if not DEV_GUILD_ID and not getattr(self, "_purged", False):
            self._purged = True
            await self._purge_guild_commands()
        # old open sessions still show the position dropdown: swap in the Yes/Maybe/No buttons
        for s in db.open_sessions():
            if s["message_id"]:
                try:
                    await refresh_message(self, s["id"])
                except Exception:
                    log.warning("could not refresh session %s on startup", s["id"])

    async def _purge_guild_commands(self):
        """Remove leftover server-specific commands (from an earlier DEV_GUILD_ID run)
        so they don't show up twice next to the global ones."""
        for g in self.guilds:
            try:
                if await self.tree.fetch_commands(guild=g):
                    self.tree.clear_commands(guild=g)
                    await self.tree.sync(guild=g)
                    log.info("Removed stale server-specific commands from guild %s", g.id)
            except discord.HTTPException:
                log.warning("Could not check commands for guild %s", g.id)

    @tasks.loop(seconds=60)
    async def housekeeping(self):
        now = int(_time.time())
        for s in db.open_sessions():
            try:
                if not s["reminded"] and 0 < s["start_ts"] - now <= REMIND_MINUTES * 60:
                    db.mark_reminded(s["id"])
                    people = [r for r in db.rsvps(s["id"]) if r["status"] in ("yes", "maybe")]
                    if people and s["remind_mode"] != "none":
                        await self.send_reminders(s, people)
                if now > s["start_ts"] + CLOSE_AFTER_HOURS * 3600:
                    db.set_status(s["id"], "closed")
                    await refresh_message(self, s["id"])
            except (discord.NotFound, discord.Forbidden):
                db.set_status(s["id"], "closed")  # message/channel gone
            except Exception:
                log.exception("housekeeping failed for session %s", s["id"])

    async def send_reminders(self, s, people):
        mode = s["remind_mode"]
        ts = s["start_ts"]
        link = f"https://discord.com/channels/{s['guild_id']}/{s['channel_id']}/{s['message_id']}"
        failed = []
        if mode in ("dm", "both"):
            for r in people:
                rsvp = STATUS_LABEL.get(r["status"], r["status"])
                try:
                    dm = await self.create_dm(discord.Object(id=r["user_id"]))
                    await dm.send(f"⏰ **{s['title']}** kicks off <t:{ts}:R>!\nYour RSVP: **{rsvp}**\n{link}")
                except (discord.Forbidden, discord.HTTPException):
                    failed.append(r)  # DMs closed or user unreachable
        # who gets an @ping in the channel: everyone for channel/both, only failed DMs for dm mode
        pinged = people if mode in ("channel", "both") else failed
        if pinged:
            mentions = " ".join(f"<@{r['user_id']}>" for r in pinged)
            note = "" if mode in ("channel", "both") else " (couldn't DM you)"
            channel = self.get_channel(s["channel_id"]) or await self.fetch_channel(s["channel_id"])
            await channel.send(
                f"⏰ **{s['title']}** kicks off <t:{ts}:R>! {mentions}{note}",
                reference=channel.get_partial_message(s["message_id"]),
                allowed_mentions=discord.AllowedMentions(users=True),
            )

    @housekeeping.before_loop
    async def _wait(self):
        await self.wait_until_ready()


bot = ProClubsBot()
session_group = app_commands.Group(name="game", description="Pro Clubs sessions", guild_only=True)


async def tz_autocomplete(interaction: discord.Interaction, current: str):
    cur = current.lower().replace(" ", "_")
    matches = [z for z in ALL_TZ if cur in z.lower()][:25]
    return [app_commands.Choice(name=z, value=z) for z in matches]


async def session_autocomplete(interaction: discord.Interaction, current: str):
    out = []
    for s in db.open_sessions(interaction.guild_id):
        label = f"#{s['id']} {s['title']}"
        if current.lower() in label.lower():
            out.append(app_commands.Choice(name=label[:100], value=s["id"]))
    return out[:25]


@session_group.command(name="create", description="Schedule a Pro Clubs session")
@app_commands.describe(
    date="YYYY-MM-DD, DD/MM, today, tomorrow, or a weekday (fri)",
    time="e.g. 20:30, 8pm, 8:30pm",
    formation="Optional formation to show on the post",
    title="Optional title (default: Pro Clubs Session)",
    timezone="Override your saved timezone (e.g. Europe/London)",
    reminder="How to remind players before kickoff (default: ping in channel)",
)
@app_commands.choices(
    formation=[app_commands.Choice(name=f, value=f) for f in FORMATIONS],
    reminder=[
        app_commands.Choice(name="Ping players in the channel", value="channel"),
        app_commands.Choice(name="DM each player", value="dm"),
        app_commands.Choice(name="Both channel ping and DM", value="both"),
        app_commands.Choice(name="No reminder", value="none"),
    ],
)
@app_commands.autocomplete(timezone=tz_autocomplete)
async def create(
    interaction: discord.Interaction,
    date: str,
    time: str,
    formation: Optional[app_commands.Choice[str]] = None,
    title: str = "Pro Clubs Session",
    timezone: Optional[str] = None,
    reminder: Optional[app_commands.Choice[str]] = None,
):
    if CAPTAIN_ROLE_ID and not _is_captain(interaction):
        return await interaction.response.send_message(
            f"❌ Only <@&{CAPTAIN_ROLE_ID}> can create sessions.", ephemeral=True
        )
    if SESSIONS_CHANNEL_ID and interaction.channel_id != SESSIONS_CHANNEL_ID:
        return await interaction.response.send_message(
            f"❌ Create sessions in <#{SESSIONS_CHANNEL_ID}>.", ephemeral=True
        )
    tz = timezone or db.get_tz(interaction.user.id) or "UTC"
    try:
        ZoneInfo(tz)
        ts = to_timestamp(date, time, tz)
    except Exception as e:
        return await interaction.response.send_message(f"❌ {e}", ephemeral=True)
    if ts < int(_time.time()):
        return await interaction.response.send_message("❌ That time is in the past.", ephemeral=True)

    await interaction.response.defer()
    sid = db.create_session(
        interaction.guild_id, interaction.channel_id, interaction.user.id, title[:100], formation.value if formation else "", ts,
        reminder.value if reminder else "channel",
    )
    session = db.get_session(sid)
    embed = build_message(session)
    role_id = 0
    if not SESSION_PING_OFF:
        if SESSION_PING_ROLE_ID:
            role_id = SESSION_PING_ROLE_ID
        else:
            role = discord.utils.get(interaction.guild.roles, name=SESSION_PING_ROLE_NAME)
            if role:
                role_id = role.id
            else:
                log.warning("Role %r not found in guild %s - no session ping sent", SESSION_PING_ROLE_NAME, interaction.guild_id)
    if role_id:
        ping_text = (
            f"📣 <@&{role_id}> A new session has been set up by {interaction.user.mention}: "
            f"**{session['title']}** on <t:{ts}:F> (<t:{ts}:R>). RSVP below: Yes, Maybe or No!"
        )
        allowed = discord.AllowedMentions(everyone=False, roles=[discord.Object(id=role_id)], users=False)
    else:
        ping_text, allowed = None, discord.AllowedMentions.none()
    msg = await interaction.followup.send(
        content=ping_text, embed=embed, view=SessionView(sid), wait=True,
        allowed_mentions=allowed,
    )
    db.set_message(sid, msg.id)
    if not (timezone or db.get_tz(interaction.user.id)):
        await interaction.followup.send(
            "ℹ️ I used **UTC** because you haven't set a timezone. Run `/timezone` to save yours.",
            ephemeral=True,
        )


def _is_captain(interaction: discord.Interaction) -> bool:
    """True for server managers, or members holding CAPTAIN_ROLE_ID."""
    if interaction.permissions.manage_guild:
        return True
    roles = getattr(interaction.user, "roles", [])
    return bool(CAPTAIN_ROLE_ID) and any(r.id == CAPTAIN_ROLE_ID for r in roles)


def _can_manage(interaction: discord.Interaction, session) -> bool:
    return interaction.user.id == session["creator_id"] or _is_captain(interaction)


@session_group.command(name="cancel", description="Cancel a session (host or server managers)")
@app_commands.autocomplete(session_id=session_autocomplete)
async def cancel(interaction: discord.Interaction, session_id: int):
    session = db.get_session(session_id)
    if not session or session["guild_id"] != interaction.guild_id:
        return await interaction.response.send_message("Session not found.", ephemeral=True)
    if not _can_manage(interaction, session):
        return await interaction.response.send_message("Only the host can cancel this.", ephemeral=True)
    db.set_status(session_id, "cancelled")
    await interaction.response.defer(ephemeral=True)
    await refresh_message(interaction.client, session_id)
    await interaction.followup.send("Session cancelled.", ephemeral=True)


@session_group.command(name="edit", description="Change a game's formation, time, title or reminder")
@app_commands.describe(
    session_id="Which game to edit",
    formation="New formation to show on the post",
    date="New date: YYYY-MM-DD, DD/MM, today, tomorrow or a weekday (keeps the current date if empty)",
    time="New time, e.g. 20:30 or 8pm (keeps the current time if empty)",
    title="New title",
    timezone="Timezone for the new date/time (default: your saved timezone)",
    reminder="New reminder style",
)
@app_commands.choices(
    formation=[app_commands.Choice(name=f, value=f) for f in FORMATIONS],
    reminder=[
        app_commands.Choice(name="Ping players in the channel", value="channel"),
        app_commands.Choice(name="DM each player", value="dm"),
        app_commands.Choice(name="Both channel ping and DM", value="both"),
        app_commands.Choice(name="No reminder", value="none"),
    ],
)
@app_commands.autocomplete(session_id=session_autocomplete, timezone=tz_autocomplete)
async def edit(
    interaction: discord.Interaction,
    session_id: int,
    formation: Optional[app_commands.Choice[str]] = None,
    date: Optional[str] = None,
    time: Optional[str] = None,
    title: Optional[str] = None,
    timezone: Optional[str] = None,
    reminder: Optional[app_commands.Choice[str]] = None,
):
    session = db.get_session(session_id)
    if not session or session["guild_id"] != interaction.guild_id or session["status"] != "open":
        return await interaction.response.send_message("Open game not found.", ephemeral=True)
    if not _can_manage(interaction, session):
        return await interaction.response.send_message("Only the host can edit this.", ephemeral=True)
    if not any([formation, date, time, title, reminder]):
        return await interaction.response.send_message("Nothing to change - pick at least one option.", ephemeral=True)

    changes: dict = {}
    time_changed = False
    new_ts = session["start_ts"]
    if date or time:
        tz = timezone or db.get_tz(interaction.user.id) or "UTC"
        try:
            cur = datetime.fromtimestamp(session["start_ts"], ZoneInfo(tz))
            new_ts = to_timestamp(date or cur.strftime("%Y-%m-%d"), time or cur.strftime("%H:%M"), tz)
        except Exception as e:
            return await interaction.response.send_message(f"❌ {e}", ephemeral=True)
        if new_ts < int(_time.time()):
            return await interaction.response.send_message("❌ That time is in the past.", ephemeral=True)
        if new_ts != session["start_ts"]:
            changes["start_ts"] = new_ts
            changes["reminded"] = 0  # send the reminder again for the new time
            time_changed = True
    if title:
        changes["title"] = title[:100]
    if reminder:
        changes["remind_mode"] = reminder.value

    await interaction.response.defer(ephemeral=True)
    formation_changed = bool(formation and formation.value != session["formation"])
    if formation_changed:
        changes["formation"] = formation.value
    if changes:
        db.update_session(session_id, **changes)
    await refresh_message(interaction.client, session_id)

    # tell the players what changed
    parts, ping = [], set()
    if time_changed:
        parts.append(f"🕒 New time: <t:{new_ts}:F> (<t:{new_ts}:R>)")
        ping |= {r["user_id"] for r in db.rsvps(session_id) if r["status"] in ("yes", "maybe")}
    if formation_changed:
        parts.append(f"📋 Formation is now **{formation.value}**.")
    if parts:
        latest = db.get_session(session_id)
        try:
            channel = interaction.client.get_channel(latest["channel_id"]) or await interaction.client.fetch_channel(latest["channel_id"])
            mentions = " ".join(f"<@{u}>" for u in sorted(ping))
            await channel.send(
                f"✏️ **{latest['title']}** updated by {interaction.user.mention}\n" + "\n".join(parts)
                + (f"\n{mentions}" if mentions and time_changed else ""),
                reference=channel.get_partial_message(latest["message_id"]),
                allowed_mentions=discord.AllowedMentions(users=True),
            )
        except (discord.NotFound, discord.Forbidden):
            pass
    summary = "Updated."
    await interaction.followup.send(summary, ephemeral=True)


@session_group.command(name="kick", description="Remove a player from a position (host or managers)")
@app_commands.autocomplete(session_id=session_autocomplete)
async def kick(interaction: discord.Interaction, session_id: int, player: discord.Member):
    session = db.get_session(session_id)
    if not session or session["guild_id"] != interaction.guild_id:
        return await interaction.response.send_message("Session not found.", ephemeral=True)
    if not _can_manage(interaction, session):
        return await interaction.response.send_message("Only the host can do that.", ephemeral=True)
    db.clear_user(session_id, player.id)
    await interaction.response.defer(ephemeral=True)
    await refresh_message(interaction.client, session_id)
    await interaction.followup.send(f"Removed {player.display_name}.", ephemeral=True)


@session_group.command(name="list", description="Upcoming sessions in this server")
async def list_sessions(interaction: discord.Interaction):
    rows = db.open_sessions(interaction.guild_id)
    if not rows:
        return await interaction.response.send_message("No upcoming sessions.", ephemeral=True)
    lines = []
    for s in rows[:15]:
        rs = db.rsvps(s["id"])
        n = {k: sum(1 for r in rs if r["status"] == k) for k in ("yes", "maybe", "no")}
        link = f"https://discord.com/channels/{s['guild_id']}/{s['channel_id']}/{s['message_id']}"
        lines.append(f"**#{s['id']}** [{s['title']}]({link}) · <t:{s['start_ts']}:f> · ✅ {n['yes']} ❓ {n['maybe']} ❌ {n['no']}")
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@bot.tree.command(name="timezone", description="Save your timezone for scheduling")
@app_commands.describe(timezone="e.g. Asia/Kolkata, Europe/London, America/New_York")
@app_commands.autocomplete(timezone=tz_autocomplete)
async def timezone_cmd(interaction: discord.Interaction, timezone: str):
    if timezone not in ALL_TZ:
        return await interaction.response.send_message("Unknown timezone — pick one from the suggestions.", ephemeral=True)
    db.set_tz(interaction.user.id, timezone)
    await interaction.response.send_message(f"Timezone saved: **{timezone}**", ephemeral=True)


@bot.tree.command(name="club", description="How to find and join our club in EA FC Pro Clubs")
async def club_cmd(interaction: discord.Interaction):
    names = [n for n in (CLUB_ALSO, CLUB_NAME) if n]   # Millennial UTD is listed first
    embed = discord.Embed(
        title=f"Find {' and '.join(names)} in EA FC",
        description=f"Our clubs: {', then '.join(f'**{n}**' for n in names)}\n"
                    f"Language: **{CLUB_LANGUAGE}**\n"
                    f"Matchmaking Region: **{CLUB_REGION}**",
        color=0x2ECC71,
    )
    embed.add_field(
        name="1. Open Pro Clubs",
        value="From the EA FC main menu, go to **Pro Clubs** and open the **Clubs** / **Find a Club** section.",
        inline=False,
    )
    embed.add_field(
        name="2. Search by name",
        value=f"Search for {' or '.join(f'**{n}**' for n in names)} (type it exactly). If several clubs show up, "
              "pick the one with our crest. Don't see it? Check that you searched on the same platform as us "
              "and clear any filters.",
        inline=False,
    )
    embed.add_field(
        name="3. Request to join",
        value="Open the club and choose **Request to Join**. Then post your EA ID / gamertag here so a "
              "Captain can accept you quickly.",
        inline=False,
    )
    embed.add_field(
        name="Can't find it?",
        value="Tell a **MRFC Captain** your exact EA ID. They can invite you directly from inside the game.",
        inline=False,
    )
    if CLUB_EXTRA:
        embed.add_field(name="Note", value=CLUB_EXTRA[:1000], inline=False)
    embed.set_footer(text="Menu names can differ slightly between game updates.")
    await interaction.response.send_message(embed=embed)  # public: visible to everyone in the channel


bot.tree.add_command(session_group)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    """Log the error and tell the user, instead of leaving the command on 'thinking...'."""
    original = getattr(error, "original", error)
    log.error("Command failed: %s", getattr(interaction.command, "qualified_name", "?"), exc_info=original)
    msg = f"⚠️ Something went wrong ({type(original).__name__}: {str(original)[:150]}). Please try again."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except discord.HTTPException:
        pass

if __name__ == "__main__":
    bot.run(TOKEN)
