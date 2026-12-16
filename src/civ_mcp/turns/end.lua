local why = checkTurn()
if why then row("blocked",why) return end
if congress() or hasBlock() or not UI.CanEndTurn() then row("blocked","turn_blocked") return end
for _,id in ipairs(NotificationManager.GetList(me) or {}) do
    local n = NotificationManager.Find(me,id)
    if n and not n:IsDismissed() and n:GetEndTurnBlocking() and
        n:GetEndTurnBlocking() ~= EndTurnBlockingTypes.NO_ENDTURN_BLOCKING then
        row("blocked","notification") return
    end
end
for _,u in player:GetUnits():Members() do
    if not u:IsDelayedDeath() and ready(u) then row("blocked","orders") return end
end
for _,city in player:GetCities():Members() do
    if city:GetBuildQueue():GetSize()==0 then row("blocked","production") return end
end
if tech:GetResearchingTech()<0 or culture:GetProgressingCivic()<0 then row("blocked","research") return end
-- @poll
-- IsTurnActiveComplete can precede the local yields and governor update.
-- Use the UI event in addition to the normal activity checks.
local fast = _CivMcpFast
if Events and Events.LocalPlayerTurnBegin then
    local event = Events.LocalPlayerTurnBegin
    if fast.onBegin then event.Remove(fast.onBegin) end
    fast.onBegin = function()
        event.Remove(fast.onBegin)
        fast.onBegin = nil
    end
    event.Add(fast.onBegin)
end
UI.RequestAction(ActionTypes.ACTION_ENDTURN)
row("end",turn)
