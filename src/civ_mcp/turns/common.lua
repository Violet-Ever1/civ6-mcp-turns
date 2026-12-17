-- Shared UI-only predicates for reads, orders, and settlement polling.
local me = Game.GetLocalPlayer()
assert(me and me >= 0 and Players[me], "no local player")
local player = Players[me]
local vis = assert(PlayersVisibility[me], "visibility unavailable")
local tech, culture = player:GetTechs(), player:GetCulture()
local res, dip = player:GetResources(), player:GetDiplomacy()
local width, height = Map.GetGridSize()
local turn = Game.GetCurrentGameTurn()
local multi = GameConfiguration.IsAnyMultiplayer()
local function visible(x,y)
    return x and y and x >= 0 and x < width and y >= 0 and y < height and vis:IsVisible(x,y)
end
local function join(...)
    local fields = {}
    for i = 1, select("#", ...) do
        local v = select(i, ...)
        -- Locale-sensitive %c also matches some UTF-8 continuation bytes.
        fields[i] = v == nil and "" or tostring(v):gsub("[|%z\001-\031\127]", " ")
    end
    return table.concat(fields,"|")
end
local function row(...) emit(join(...)) end
local function named(tbl, val)
    for k,v in pairs(tbl) do if v == val then return k end end
    return "UNKNOWN_" .. tostring(val)
end
local function showing(name)
    local control = ContextPtr:LookUpControl("/InGame/" .. name)
    return control and not control:IsHidden() or false
end
local function cinematic()
    return UI and UI.GetInterfaceMode and InterfaceModeTypes
        and UI.GetInterfaceMode()==InterfaceModeTypes.CINEMATIC
end
local function gameOver()
    local winner = Game.GetWinningTeam()
    if winner and winner >= 0 then
        if winner == player:GetTeam() then return "victory" end
        return "defeat"
    end
    if not player:IsAlive() then return "eliminated" end
    if showing("EndGameMenu") then return "game_over" end
    return ""
end
local function active()
    return player:IsTurnActive() and player:IsTurnActiveComplete()
        and not UI.IsProcessingMessages() and not UI.HasSentTurnComplete()
end
local function session()
    if showing("DiplomacyActionView") or showing("DiplomacyDealView") then return true end
    for i = 0, 62 do
        if i ~= me and Players[i] and dip:HasMet(i) then
            local sid = DiplomacyManager.FindOpenSessionID(me, i)
            if sid and sid >= 0 then return true end
        end
    end
    return false
end
local function congress()
    if not Game.GetWorldCongress then return false end
    local wc = Game.GetWorldCongress()
    if not wc then return false end
    -- A zero countdown includes the player's ordinary turn before voting.
    -- Stop for the actual session, an enabled voting stage or its UI blocker.
    if wc:IsInSession() or showing("WorldCongressIntro") then return true end
    if Game.GetCurrentTurnSegment and DB and DB.MakeHash then
        local stage = Game.GetCurrentTurnSegment()
        if stage == DB.MakeHash("TURNSEG_WORLDCONGRESS_1")
            or stage == DB.MakeHash("TURNSEG_WORLDCONGRESS_2") then return true end
    end
    local block = EndTurnBlockingTypes and EndTurnBlockingTypes.ENDTURN_BLOCKING_WORLD_CONGRESS_SESSION
    return block ~= nil and NotificationManager.GetFirstEndTurnBlocking(me) == block or false
end
local function hasBlock()
    return NotificationManager.GetFirstEndTurnBlocking(me) ~= EndTurnBlockingTypes.NO_ENDTURN_BLOCKING
end
local function ready(u)
    return u:IsReadyToMove() or u:IsReadyToSelect()
end
local function checkTurn()
    if multi or not _CivMcpFast or _CivMcpFast.session ~= expectedSession
        or turn ~= expectedTurn or me ~= expectedPlayer then return "stale_game" end
    if gameOver() ~= "" or not active() then return "inactive" end
    if cinematic() or showing("NaturalDisasterPopup") then return "cinematic" end
    if session() then return "diplomacy" end
end
