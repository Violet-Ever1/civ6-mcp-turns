-- @section empire
if not _CivMcpFast then _CivMcpFast = {session=nonce} end
local cfg = PlayerConfigurations[me]
local treasury = player:GetTreasury()
local gov = player.GetGovernors and player:GetGovernors()
local balance = treasury:GetGoldYield() - treasury:GetTotalMaintenance()
local govPoints = gov and gov:GetGovernorPoints() - gov:GetGovernorPointsSpent() or 0
row("game", _CivMcpFast.session, cfg:GetCivilizationTypeName(), cfg:GetLeaderTypeName(),
    GameConfiguration.GetValue("GAME_SYNC_RANDOM_SEED"), me, turn, width, height,
    Map.IsWrapX(), multi, active(), gameOver(), player:GetScore())
row("economy", treasury:GetGoldBalance(), balance, tech:GetScienceYield(),
    culture:GetCultureYield(), player:GetReligion():GetFaithBalance(),
    player.GetFavor and player:GetFavor() or 0, govPoints, player:GetInfluence():GetTokensToGive(),
    player:GetTrade():GetOutgoingRouteCapacity())
-- @section cities
for _,city in player:GetCities():Members() do
    local q = city:GetBuildQueue()
    local growth = city:GetGrowth()
    local loyalty = city.GetCulturalIdentity and city:GetCulturalIdentity()
    local h = q:GetSize() > 0 and q:GetCurrentProductionTypeHash() or 0
    local item = h ~= 0 and GameInfo.Types[h]
    local damage = 0
    local damaged = {}
    for _,district in city:GetDistricts():Members() do
        if district:GetType() == GameInfo.Districts.DISTRICT_CITY_CENTER.Index then
            damage = district:GetDamage(DefenseTypes.DISTRICT_GARRISON)
            if district.GetMaxDamage and district.GetDefenseStrength and DefenseTypes.DISTRICT_OUTER ~= nil then
                local outer = DefenseTypes.DISTRICT_OUTER
                row("defense",city:GetID(),district:GetMaxDamage(DefenseTypes.DISTRICT_GARRISON),
                    district:GetMaxDamage(outer),district:GetDamage(outer),
                    math.floor(district:GetDefenseStrength()+0.5))
            end
        elseif district:IsPillaged() then
            table.insert(damaged, GameInfo.Districts[district:GetType()].DistrictType)
        end
    end
    row("city",city:GetID(),Locale.Lookup(city:GetName()),city:GetX(),city:GetY(),
        city:GetPopulation(),city:GetYield(0),city:GetYield(1),city:GetYield(2),
        city:GetYield(3),city:GetYield(4),city:GetYield(5),growth:GetHousing(),
        growth:GetAmenities(),growth:GetTurnsUntilGrowth(),growth:GetFoodSurplus(),
        loyalty and loyalty:GetLoyalty() or 100,loyalty and loyalty:GetLoyaltyPerTurn() or 0,
        item and item.Type or (h ~= 0 and "UNKNOWN" or ""),
        h ~= 0 and q:GetTurnsLeft() or 0, q:GetSize(),damage,table.concat(damaged,","),
        #(city:GetTrade():GetOutgoingRoutes() or {}))
end
-- @section units
for _,u in player:GetUnits():Members() do
    if u:GetX() >= 0 and not u:IsDelayedDeath() then
        local def = GameInfo.Units[u:GetType()]
        row("unit",u:GetID(),def.UnitType,u:GetX(),u:GetY(),u:GetMovesRemaining(),u:GetMaxMoves(),
            u:GetMaxDamage()-u:GetDamage(),u:GetMaxDamage(),u:GetBuildCharges() or 0,
            def.Combat or 0,def.RangedCombat or 0,def.Range or 0,
            def.FormationClass,ready(u),named(ActivityTypes,UnitManager.GetActivityType(u)))
    end
end
-- @section resources
for r in GameInfo.Resources() do
    if res:IsResourceVisible(r.Index) then
        local amount = res:GetResourceAmount(r.Index)
        if amount > 0 or r.ResourceClassType == "RESOURCECLASS_STRATEGIC" then
            row("resource",r.ResourceType,r.ResourceClassType,amount,
                res.GetResourceStockpileCap and res:GetResourceStockpileCap(r.Index) or 0,
                res.GetResourceAccumulationPerTurn and res:GetResourceAccumulationPerTurn(r.Index) or 0,
                res.GetUnitResourceDemandPerTurn and res:GetUnitResourceDemandPerTurn(r.Index) or 0)
        end
    end
end
-- @section research
local ti, ci = tech:GetResearchingTech(), culture:GetProgressingCivic()
row("research", ti >= 0 and GameInfo.Technologies[ti].TechnologyType or "",
    ti >= 0 and tech:GetTurnsLeft() or 0, ci >= 0 and GameInfo.Civics[ci].CivicType or "",
    ci >= 0 and culture:GetTurnsLeft() or 0)
for t in GameInfo.Technologies() do
    if tech:CanResearch(t.Index) and not tech:HasTech(t.Index) then
        row("tech",t.TechnologyType,tech:GetResearchCost(t.Index),tech:GetResearchProgress(t.Index),
            tech:HasBoostBeenTriggered(t.Index))
    end
end
for c in GameInfo.Civics() do
    if culture:CanProgress(c.Index) and not culture:HasCivic(c.Index) then
        row("civic",c.CivicType,culture:GetCultureCost(c.Index),culture:GetCulturalProgress(c.Index),
            culture:HasBoostBeenTriggered(c.Index))
    end
end
-- @section diplomacy
for i = 0, 62 do
    if i ~= me and Players[i] and dip:HasMet(i) then
        local civ = PlayerConfigurations[i]:GetCivilizationTypeName()
        if civ ~= "CIVILIZATION_FREE_CITIES" and Players[i]:IsAlive() then
            local sid = DiplomacyManager.FindOpenSessionID(me,i)
            local state = ""
            if Players[i]:IsMajor() then
                local idx = Players[i]:GetDiplomaticAI():GetDiplomaticStateIndex(me)
                local r = idx and GameInfo.DiplomaticStates[idx]
                state = r and r.StateType or tostring(idx or "")
            end
            row("diplo",i,civ,Players[i]:IsMajor(),dip:IsAtWarWith(i),
                sid ~= nil and sid >= 0,state)
        end
    end
end
-- @section blockers
local first = NotificationManager.GetFirstEndTurnBlocking(me)
local none = EndTurnBlockingTypes.NO_ENDTURN_BLOCKING
row("status",UI.CanEndTurn(),first ~= none and named(EndTurnBlockingTypes,first) or "",
    session(),congress(),UI.HasSentTurnComplete())
for _,id in ipairs(NotificationManager.GetList(me) or {}) do
    local e = NotificationManager.Find(me,id)
    if e and not e:IsDismissed() then
        local bt = e:GetEndTurnBlocking()
        row("notice",e:GetTypeName(),bt and bt ~= none and named(EndTurnBlockingTypes,bt) or "",
            e:GetAddedTurn() or -1, e:GetMessage() or "")
    end
end
-- @section visible_map
-- Only inspect a plot after the visibility test. UI-level unit visibility
-- also excludes stealth units on a visible plot. Never walk foreign rosters.
local old = _CivMcpFast.ticket == prior and _CivMcpFast.tiles
local current = {}
local count = 0
for y = 0, height-1 do
    for x = 0, width-1 do
        if vis:IsVisible(x,y) then
            local pl = Map.GetPlot(x,y)
            local idx = pl:GetIndex()
            local imp,feature,resource = pl:GetImprovementType(),pl:GetFeatureType(),pl:GetResourceType()
            local tile = join("tile",idx,x,y,GameInfo.Terrains[pl:GetTerrainType()].TerrainType,
                feature >= 0 and GameInfo.Features[feature].FeatureType or "",
                resource >= 0 and res:IsResourceVisible(resource) and GameInfo.Resources[resource].ResourceType or "",
                imp >= 0 and GameInfo.Improvements[imp].ImprovementType or "",
                imp >= 0 and pl:IsImprovementPillaged() or false,pl:GetOwner(),pl:GetRouteType(),
                pl:IsWater(),pl:IsImpassable(),pl:GetMovementCost(),pl:IsRiver(),
                pl:GetYield(0),pl:GetYield(1),pl:GetYield(2))
            count = count+1
            current[idx] = tile
            if not old or old[idx] ~= tile then emit(tile) end
            local others = Map.GetUnitsAt(x,y)
            if others then
                for u in others:Units() do
                    if vis:IsUnitVisible(u) and not u:IsDelayedDeath() and u:GetOwner() ~= me then
                        local owner = u:GetOwner()
                        local def = GameInfo.Units[u:GetType()]
                        row("contact",owner,u:GetID(),def.UnitType,x,y,u:GetMaxDamage()-u:GetDamage(),
                            def.Combat or 0,def.RangedCombat or 0,def.Bombard or 0,
                            owner == 63 or dip:IsAtWarWith(owner))
                    end
                end
            end
        end
    end
end
if old then
    for idx in pairs(old) do if not current[idx] then row("hidden",idx) end end
end
_CivMcpFast.tiles = current
_CivMcpFast.ticket = nonce
row("map",nonce,old ~= nil and old ~= false,count)
