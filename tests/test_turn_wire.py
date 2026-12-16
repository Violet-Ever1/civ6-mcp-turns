"""Game-side fair-play and wire tests. No real game connection."""

import asyncio
import re

import pytest
from lupa import lua51
from test_fast_turns import state

from civ_mcp import tuner_client
from civ_mcp.connection import GameConnection, LuaError
from civ_mcp.turns.orders import end_code, order_code, poll_code
from civ_mcp.turns.plan import Command
from civ_mcp.turns.state import script, snapshot_chunks
from civ_mcp.turns.wire import Channel, Timing, frame


def test_lua51_compilation_of_all_chunks():
    runtime = lua51.LuaRuntime()
    s = state()
    orders = order_code(s, [Command(id="hold", unit_id=65537, action="skip")])
    for body in [
        *snapshot_chunks("abc"),
        *snapshot_chunks("abc", split=True),
        orders,
        end_code(s),
        poll_code(s),
    ]:
        runtime.compile(frame(body, "PREFIX:"))
        for forbidden in (
            "FinishMoves",
            ":SetDamage",
            ":SetPromotion",
            "SetResearchingTech",
            "NotificationManager.Dismiss",
            "SetHide(",
            "DEBUG_",
            "GameCore",
            "ExecuteLua",
            "RevealAll",
            "SetProperty(",
            "SetVisibility",
        ):
            assert forbidden not in body


def test_visibility_is_checked_before_plot_and_before_contact():
    # A hidden plot, stealth unit, invisible resource or lookup of an unmet
    # leader will fail the test at the moment of access, even if not printed.
    rules = r"""
    local rows={}
    function emit(x) table.insert(rows,x) end
    local nonce="test"
    local prior=""
    local function zero() return 0 end
    local function no() return false end
    local function yes() return true end
    Game={GetLocalPlayer=zero,GetCurrentGameTurn=zero}
    GameConfiguration={IsAnyMultiplayer=no}
    local function trap() error("out of view") end
    local fogged=setmetatable({}, {__index=trap})
    local visibleUnit={
      IsDelayedDeath=no,GetOwner=function() return 1 end,
      GetType=zero,GetID=function()return 77 end,GetDamage=zero,GetMaxDamage=function()return 100 end}
    PlayersVisibility={[0]={
       IsVisible=function(self,x,y) return x==1 and y==0 end,
       IsUnitVisible=function(self,unit) return unit==visibleUnit end}}
    Players={[0]={GetTechs=no,GetCulture=no,
        GetResources=function()return {IsResourceVisible=no}end,
        GetDiplomacy=function()return {IsAtWarWith=yes,HasMet=no}end},
        [1]=fogged}
    GameInfo={Terrains={[0]={TerrainType="TERRAIN_GRASS"}},Units={[0]={UnitType="UNIT_TEST",Combat=15}},
        Resources=fogged}
    PlayerConfigurations=fogged
    Map={
       GetGridSize=function()return 2,2 end,
       GetPlot=function(x,y)
          if x~=1 or y~=0 then trap() end
          return {GetIndex=function()return 1 end, GetImprovementType=function()return -1 end,
             GetFeatureType=function()return -1 end,GetResourceType=zero,GetTerrainType=zero,
             GetOwner=zero,GetRouteType=zero,IsWater=no,IsImpassable=no,GetMovementCost=zero,
             IsRiver=no,GetYield=zero}
       end,
       GetUnitsAt=function(x,y)
          if x~=1 or y~=0 then trap() end
          return {Units=function() local i=0 return function()
             i=i+1
             return ({fogged,visibleUnit})[i]
          end end}
       end}
    _CivMcpFast={}
    """
    snap = script("snapshot")
    contacts = snap.split("-- @section visible_map")[1]
    dip = snap.split("-- @section diplomacy")[1].split("-- @section")[0]
    body = rules + script("common") + dip + contacts + "\nreturn table.concat(rows,';')"
    rows = lua51.LuaRuntime().execute(body)
    assert (
        "tile|1|1|0" in rows and "contact|1|77" in rows and "map|test|false|1" in rows
    )
    assert "diplo" not in rows and "RESOURCE_" not in rows


def test_ui_says_can_end_but_blocking_notification_wins():
    body = (
        """
    local rows={}
    function emit(s) table.insert(rows,s) end
    local function yes() return true end
    local function no() return false end
    local function zero() return 0 end
    local expectedPlayer,expectedSession,expectedTurn=0,"alpha",10
    _CivMcpFast={session="alpha"}
    GameConfiguration={IsAnyMultiplayer=no}
    Map={GetGridSize=function()return 4,4 end}
    Game={GetCurrentGameTurn=function()return 10 end,GetLocalPlayer=zero,GetWinningTeam=function()return nil end}
    PlayersVisibility={[0]={}}
    Players={[0]={GetTechs=no,GetCulture=no,GetResources=no,GetDiplomacy=no,IsAlive=yes,
        IsTurnActive=yes,IsTurnActiveComplete=yes}}
    ContextPtr={LookUpControl=no}
    UI={CanEndTurn=yes,IsProcessingMessages=no,HasSentTurnComplete=no, RequestAction=function()error("unsafe end turn")end}
    NotificationManager={GetFirstEndTurnBlocking=function()return 11 end}
    EndTurnBlockingTypes={NO_ENDTURN_BLOCKING=0}
    local function check()
    """
        + script("common")
        + script("end")
        + "\nend\ncheck()\nreturn rows[1]"
    )
    assert lua51.LuaRuntime().execute(body) == "blocked|turn_blocked"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("", "closed"),
        ("Controls.Close.IsDisabled=yes", "unavailable"),
        ("Controls.Close.IsHidden=yes", "unavailable"),
        ("ContextPtr.IsHidden=yes", "gone"),
        ("expectedTurn=6", "unavailable"),
        ("expectedPlayer=2", "unavailable"),
        ("GameConfiguration.IsAnyMultiplayer=yes", "unavailable"),
        ("InterfaceModeTypes.CINEMATIC=3", "unavailable"),
    ],
)
def test_report_handler_only_closes_an_enabled_info_screen(change, expected):
    code = (
        """
    local answer
    function emit(s) answer=s end
    local function yes() return true end
    local function no() return false end
    local function zero() return 0 end
    local expectedTurn,expectedPlayer=9,0
    ContextPtr={IsHidden=no}
    Game={GetLocalPlayer=zero,GetCurrentGameTurn=function() return 10 end}
    GameConfiguration={IsAnyMultiplayer=no}
    UI={GetInterfaceMode=zero}
    InterfaceModeTypes={CINEMATIC=0}
    Controls={Close={IsHidden=no,IsDisabled=no}}
    local count=0
    function OnClose() count=count+1 end
    """
        + change
        + "\nlocal function test()\n"
        + script("report")
        + "end\ntest()\nreturn answer,count"
    )
    assert lua51.LuaRuntime(unpack_returned_tuples=True).execute(code) == (
        expected,
        int(expected == "closed"),
    )


class Writer:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


@pytest.mark.parametrize(
    "mode", ["ok", "incomplete", "wrong_seq", "lua", "broken", "cancel", "timeout"]
)
def test_frame_reassembly_and_no_automatic_retry(mode, monkeypatch):
    async def go():
        conn = GameConnection()
        conn.ingame_index = 11
        conn._reader = asyncio.StreamReader()
        conn._writer = writer = Writer()
        sent = []

        async def send(w, tag, body):
            sent.append(body)
            token = re.search('local prefix="([^"]+)"', body)[1]

            def feed(line):
                data = ("O\x00InGame: " + line + "\x00").encode()
                conn._reader.feed_data(
                    tuner_client.struct.pack(tuner_client.HEADER_FMT, len(data), 3)
                    + data
                )

            feed("---END---")
            feed("other:1:ignore")
            feed(token + "1:city|成都")
            if mode == "wrong_seq":
                feed(token + "3:oops")
            if mode == "lua":
                feed(token + "error:failed")
            if mode == "broken":
                conn._reader.feed_eof()
            elif mode == "cancel":
                raise asyncio.CancelledError
            elif mode != "timeout":
                feed(token + ("end:2:3" if mode == "incomplete" else "end:1:3"))

        monkeypatch.setattr(tuner_client, "send_message", send)
        m = Timing()
        ch = Channel(conn, m)
        if mode == "ok":
            assert await ch.request("return") == ["city|成都"]
            assert not writer.closed and m.report()["lua_ms"] == 3
        else:
            cls = {
                "lua": LuaError,
                "broken": EOFError,
                "cancel": asyncio.CancelledError,
                "timeout": TimeoutError,
            }.get(mode, ConnectionError)
            with pytest.raises(cls):
                await ch.request("return", timeout=0.01)
            assert not conn.is_connected and writer.closed
            assert m.report()["lua_ms"] is None
        assert len(sent) == 1

    asyncio.run(go())
