"""Football from the API of ESPN's site: free, no key, but undocumented (it may change without notice)."""

import asyncio
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from plugins_func.functions._shared import DAYS, MAX_S, italian_date, web_client
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

ROME = ZoneInfo("Europe/Rome")
ESPN = "https://site.api.espn.com/apis"
COMPETITIONS = {
    "Serie A": "ita.1",
    "Serie B": "ita.2",
    "Coppa Italia": "ita.coppa_italia",
    "Champions League": "uefa.champions",
    "Europa League": "uefa.europa",
    "Conference League": "uefa.europa.conf",
    "Mondiali": "fifa.world",
    "Europei": "uefa.euro",
    "Nations League": "uefa.nations",
}

GET_FOOTBALL_DESC = {
    "type": "function",
    "function": {
        "name": "get_football",
        "description": (
            "Calcio, partite, risultati e classifiche: \"quando gioca la Roma?\", "
            "\"che ha fatto il Milan?\", \"classifica di Serie A\"."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "team": {
                    "type": "string",
                    "description": "Squadra, per le sue partite, in inglese: Internazionale, Bayern Munich, Italy",
                },
                "competition": {
                    "type": "string",
                    "enum": list(COMPETITIONS),
                    "description": "Torneo, per classifica e partite di tutti; Serie A se non lo dice",
                },
            },
            "required": [],
        },
    },
}


async def _get_json(client, url, **params):
    return (await client.get(url, params=params)).raise_for_status().json()


def pick_team(name, teams):
    """The team meant by an Italian: men before women (".w" in the league: "Germany" is both), then
    our clubs ("Inter" is also Miami), then the exact name ("Italy" is also the under 17)."""
    def rank(team):
        league = team.get("defaultLeagueSlug", "")
        return (bool(re.search(r"\.w(?!orld)", league)), not league.startswith("ita."),
                team["displayName"].lower() != name.lower())
    return min(teams, key=rank, default=None)


def match_line(event):
    """«sabato 2 gennaio, ore 18:00: AS Roma - Frosinone (Serie A)», with the score once it has begun."""
    match = event["competitions"][0]
    kind = match["status"]["type"]
    start = datetime.fromisoformat(event["date"].replace("Z", "+00:00")).astimezone(ROME)
    day = f"{DAYS[start.weekday()]} {italian_date(start)}"
    sides = {side["homeAway"]: side for side in match["competitors"]}
    teams = f"{sides['home']['team']['displayName']} - {sides['away']['team']['displayName']}"
    cup = f" ({event['league']['abbreviation']})" if "league" in event else ""
    if kind["state"] == "pre":
        hour = f"ore {start:%H:%M}" if match.get("timeValid", True) else "ora da decidere"
        return f"{day}, {hour}: {teams}{cup}"
    if kind["state"] == "post" and not kind["completed"]:
        return f"{day}: {teams}{cup}, rinviata o sospesa"
    # The score is a dictionary in the matches of a team, a plain string in those of a competition
    goals = "-".join(score["displayValue"] if isinstance(score, dict) else str(score)
                     for score in (sides["home"].get("score"), sides["away"].get("score")))
    line = f"{day}: {teams} {goals}{cup}"
    if kind["state"] == "in":
        return f"{line}, in corso, {match['status']['displayClock']}"
    if kind["name"] == "STATUS_FINAL_AET":
        return f"{line}, dopo i supplementari"
    if kind["name"] == "STATUS_FINAL_PEN":
        winner = next(side["team"]["displayName"] for side in sides.values() if side.get("winner"))
        return f"{line}, ai rigori vince {winner}"
    return line


def matches(events, count):
    """The last and the next matches, one per line."""
    played, coming = [], []
    for event in sorted(events, key=lambda event: event["date"]):
        state = event["competitions"][0]["status"]["type"]["state"]
        (coming if state == "pre" else played).append(match_line(event))
    return ["Ultime partite:", *(played[-count:] or ["nessuna"]),
            "Prossime partite:", *(coming[:count] or ["nessuna in programma a breve"])]


def tables(standings):
    """One line per group, «Group A1: 1 Germany 12, 2 …»; none for the knockout cups."""
    lines = []
    for group in standings.get("children", []):
        rows = []
        for entry in group["standings"]["entries"]:
            stats = {stat["name"]: stat.get("value") for stat in entry["stats"]}
            rows.append((stats["rank"], f"{entry['team']['displayName']} {stats['points']:g}"))
        lines.append(f"{group['name']}: " + ", ".join(f"{rank:g} {row}" for rank, row in sorted(rows)))
    return ["Classifica (posto, squadra, punti):", *lines] if lines else []


async def team_report(client, name):
    found = await _get_json(client, "https://site.web.api.espn.com/apis/common/v3/search",
                            query=name, type="team", sport="soccer", limit=10)
    team = pick_team(name, found.get("items", []))
    if not team:
        return f"Non trovo la squadra {name}: serve il nome inglese."
    schedule = f"{ESPN}/site/v2/sports/soccer/all/teams/{team['id']}/schedule"
    past, coming = await asyncio.gather(_get_json(client, schedule),
                                        _get_json(client, schedule, fixture="true"))
    return "\n".join([team["displayName"], *matches(past["events"] + coming["events"], 3)])


async def competition_report(client, name):
    code, today = COMPETITIONS[name], datetime.now(ROME)
    scoreboard = f"{ESPN}/site/v2/sports/soccer/{code}/scoreboard"
    months = {f"{today + timedelta(days=days):%Y%m}" for days in (-15, 15)}
    standings, *boards = await asyncio.gather(
        _get_json(client, f"{ESPN}/v2/sports/soccer/{code}/standings"),
        *(_get_json(client, scoreboard, dates=month) for month in months))
    events = [event for board in boards for event in board["events"]]
    if not events:  # between two seasons: without a date it gives the last day played
        events = (await _get_json(client, scoreboard))["events"]
    return "\n".join([name, *tables(standings), *matches(events, 10)])


@register_function("get_football", GET_FOOTBALL_DESC, ToolType.SYSTEM_CTL)
async def get_football(conn: "ConnectionHandler", team: str = "", competition: str = ""):
    competition = competition or "Serie A"
    try:
        async with web_client() as client:
            report = await asyncio.wait_for(
                team_report(client, team) if team else competition_report(client, competition), MAX_S)
    except Exception as e:
        conn.logger.bind(tag=__name__).error(f"ESPN, {team or competition}: {e!r}")
        report = f"Non riesco ad avere i dati di {team or competition} in questo momento."
    return ActionResponse(Action.REQLLM, report, None)
