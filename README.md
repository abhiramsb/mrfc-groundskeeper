# MRFC_GroundsKeeper (pro-clubs-bot)

Discord bot that schedules MRFC Academy EA FC Pro Clubs sessions. A Captain creates a session with a
date and time (formation optional), players RSVP **Yes / Maybe / No** with buttons, the post shows three
clear columns of who said what, and the bot sends reminders to Yes and Maybe players before kickoff.
There are no position picks: positions are sorted out in the lobby.

## Commands
`/game create`, `/game edit`, `/game cancel`, `/game kick`, `/game list`, `/timezone`, `/club` (shows new joinees how to find and join the club in game; only visible to the person who runs it).

## Environment variables
| Variable | Meaning |
|---|---|
| `DISCORD_TOKEN` | bot token (required) |
| `CAPTAIN_ROLE_ID` | optional: ID of the **MRFC Captain** role. When set, only this role (and server managers) can create, edit, cancel and kick |
| `SESSIONS_CHANNEL_ID` | optional: ID of `#mrfc-sessions`. When set, `/game create` only works there |
| `SESSION_PING_ROLE_NAME` | optional: role pinged when a session is created. Default `Football Club` |
| `SESSION_PING_ROLE_ID` | optional: role ID, overrides the name lookup. `none` turns the session ping off |
| `CLUB_NAME` | optional: in-game club name shown by `/club`, default `MRFC Academy` |
| `CLUB_ALSO` | optional: second club name shown by `/club`, default `Millennial UTD` |
| `CLUB_LANGUAGE` | optional: language shown by `/club`, default `English only` |
| `CLUB_REGION` | optional: matchmaking region shown by `/club`, default `Southern Asia 1` |
| `CLUB_EXTRA` | optional: extra note shown at the bottom of `/club` (e.g. platform) |
| `REMIND_MINUTES` | minutes before kickoff to remind, default 15 |
| `DB_PATH` | default `proclubs.db` |
| `DEV_GUILD_ID` | optional: instant command sync to one server while testing |

Bot permissions needed in `#mrfc-sessions`: View Channel, Send Messages, Embed Links,
Read Message History.
