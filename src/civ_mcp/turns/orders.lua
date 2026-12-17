-- Preflight every independent order before submitting any of this wave.
local problem = checkTurn()
if problem then row("reject","turn",problem) return end

local function selectResearch(c)
    local science = c.action == "research"
    local item = (science and GameInfo.Technologies or GameInfo.Civics)[c.item]
    if not item then return nil, "unknown_research" end
    local current = science and tech:GetResearchingTech() or culture:GetProgressingCivic()
    if current == item.Index or (current >= 0 and not c.replace) then return nil,"research_busy" end
    local params = {}
    local op
    if science then
        if not tech:CanResearch(item.Index) or tech:HasTech(item.Index) then return nil,"locked_tech" end
        params[PlayerOperations.PARAM_TECH_TYPE] = item.Hash
        op = PlayerOperations.RESEARCH
    else
        if not culture:CanProgress(item.Index) or culture:HasCivic(item.Index) then return nil,"locked_civic" end
        params[PlayerOperations.PARAM_CIVIC_TYPE] = item.Hash
        op = PlayerOperations.PROGRESS_CIVIC
    end
    params[PlayerOperations.PARAM_INSERT_MODE] = PlayerOperations.VALUE_EXCLUSIVE
    return function() UI.RequestPlayerOperation(me,op,params) end
end

local function produce(c)
    local city = CityManager.GetCity(me,c.city_id % 65536)
    if not city or city:GetID() ~= c.city_id then return nil,"missing_city" end
    local category = c.item:match("^([A-Z]+)_")
    local tables = {UNIT=GameInfo.Units, BUILDING=GameInfo.Buildings,
        DISTRICT=GameInfo.Districts, PROJECT=GameInfo.Projects}
    local item = tables[category][c.item]
    if not item then return nil,"unknown_item" end
    local q = city:GetBuildQueue()
    if q:GetSize() > 0 and (not c.replace or q:GetCurrentProductionTypeHash() == item.Hash) then
        return nil,"production_busy"
    end
    if not q:CanProduce(item.Hash,true) then return nil,"cannot_produce" end
    local params = {}
    params[CityOperationTypes["PARAM_"..category.."_TYPE"]] = item.Hash
    if item.IsWonder or category == "DISTRICT" then
        if not visible(c.x,c.y) or Map.GetPlot(c.x,c.y):GetOwner() ~= me then
            return nil,"invalid_placement"
        end
        params[CityOperationTypes.PARAM_X] = c.x
        params[CityOperationTypes.PARAM_Y] = c.y
    elseif c.x then
        return nil,"unexpected_placement"
    end
    params[CityOperationTypes.PARAM_INSERT_MODE] = CityOperationTypes.VALUE_EXCLUSIVE
    if not CityManager.CanStartOperation(city,CityOperationTypes.BUILD,params,true) then
        return nil,"illegal_production"
    end
    return function() CityManager.RequestOperation(city,CityOperationTypes.BUILD,params) end
end

local reserved = {}
local function moveTileProblem(unit,idx)
    if type(idx) ~= "number" or idx ~= math.floor(idx) then return "path_changed" end
    local x,y = idx % width,math.floor(idx/width)
    if not visible(x,y) then return "path_in_fog" end
    local plot = Map.GetPlot(x,y)
    local owner = plot:GetOwner()
    if owner >= 0 and owner ~= me and (plot:IsCity() or dip:IsAtWarWith(owner)) then
        return "unsafe_border"
    end
    local occupants = Map.GetUnitsAt(x,y)
    local problem
    if occupants then
        for other in occupants:Units() do
            if vis:IsUnitVisible(other) then
                if other:GetOwner() ~= me then return "occupied" end
                if GameInfo.Units[other:GetType()].FormationClass ==
                    GameInfo.Units[unit:GetType()].FormationClass then problem = "stacking" end
            end
        end
    end
    return problem
end

local function moveParams(unit,c,params)
    if not visible(c.x,c.y) then return "not_visible" end
    local dest = Map.GetPlot(c.x,c.y):GetIndex()
    local current = Map.GetPlot(unit:GetX(),unit:GetY()):GetIndex()
    if current == dest then return "already_there" end
    local blocked = moveTileProblem(unit,dest)
    if blocked then return blocked end
    local path = UnitManager.GetMoveToPath(unit,dest)
    if not path or path[#path] ~= dest then return "no_path" end
    local reachable = UnitManager.GetReachableMovement(unit)
    if not reachable then return "reachability_unavailable" end
    local reach = {}
    for _,idx in ipairs(reachable) do reach[idx]=true end
    -- A friendly formation may be passable without being a legal stop.
    -- Only advance along the requested route, never to an unrelated hex.
    local endpoint
    local reason = c.scheduled and "no_reachable_progress" or "out_of_reach"
    for _,idx in ipairs(path) do
        if idx ~= current then
            local risk = idx ~= dest and moveTileProblem(unit,idx)
            if risk and risk ~= "stacking" then return risk end
            if reach[idx] and (idx == dest or c.scheduled) then
                if risk then reason = risk else endpoint = idx end
            end
        end
    end
    if not endpoint then return reason end
    if reserved[endpoint] then return "conflicting_moves" end
    -- Re-query the exact destination that will be sent. Never rely on an
    -- unexamined queued path, never add ATTACK or step into fog.
    local actual = UnitManager.GetMoveToPath(unit,endpoint)
    if not actual or actual[#actual] ~= endpoint then return "path_changed" end
    for _,idx in ipairs(actual) do
        if idx ~= current then
            local risk = moveTileProblem(unit,idx)
            if risk and (risk ~= "stacking" or idx == endpoint) then return risk end
            if not reach[idx] and not risk then return "route_unconfirmed" end
        end
    end
    reserved[endpoint] = true
    c.toX, c.toY = endpoint % width,math.floor(endpoint/width)
    params[UnitOperationTypes.PARAM_X] = c.toX
    params[UnitOperationTypes.PARAM_Y] = c.toY
end

local function unitOrder(c)
    local unit = UnitManager.GetUnit(me,c.unit_id % 65536)
    if not unit or unit:GetID() ~= c.unit_id or unit:IsDelayedDeath() then return nil,"missing_unit" end
    local x,y = unit:GetX(),unit:GetY()
    if x ~= c.fromX or y ~= c.fromY or not visible(x,y) then return nil,"unit_changed" end
    if unit:GetMovesRemaining() <= 0 or not ready(unit) then return nil,"not_ready" end
    local params = {}
    local op
    if c.action == "move" then
        local why = moveParams(unit,c,params)
        if why then return nil,why end
        op = UnitOperationTypes.MOVE_TO
    elseif c.action == "repair" or c.action == "improve" then
        if c.x and (c.x ~= x or c.y ~= y) then return nil,"builder_off_target" end
        local pl = Map.GetPlot(x,y)
        if pl:GetOwner() ~= me then return nil,"not_owned" end
        params[UnitOperationTypes.PARAM_X] = x
        params[UnitOperationTypes.PARAM_Y] = y
        if c.action == "repair" then
            if pl:GetImprovementType()<0 or not pl:IsImprovementPillaged() then return nil,"not_pillaged" end
            op = GameInfo.UnitOperations.UNITOPERATION_REPAIR.Hash
            params[UnitOperationTypes.PARAM_IMPROVEMENT_TYPE] = GameInfo.Improvements[pl:GetImprovementType()].Hash
        else
            local item = GameInfo.Improvements[c.item]
            if not item or pl:GetImprovementType()>=0 then return nil,"invalid_improvement" end
            op = UnitOperationTypes.BUILD_IMPROVEMENT
            params[UnitOperationTypes.PARAM_IMPROVEMENT_TYPE] = item.Hash
        end
    else
        local types = {skip="SKIP_TURN",heal="HEAL",fortify="FORTIFY",alert="ALERT",sleep="SLEEP"}
        local entry = GameInfo.UnitOperations["UNITOPERATION_"..types[c.action]]
        if not entry then return nil,"unsupported_operation" end
        op = entry.Hash
    end
    if not UnitManager.CanStartOperation(unit,op,nil,params) then return nil,"illegal_unit_order" end
    return function() UnitManager.RequestOperation(unit,op,params) end
end

local prepared = {}
for i,c in ipairs(commands) do
    local handler = c.unit_id and unitOrder or (c.city_id and produce or selectResearch)
    local issue,err = handler(c)
    if not issue then row("reject",c.id,err) return end
    prepared[i] = issue
end
for i,issue in ipairs(prepared) do
    issue()
    local c = commands[i]
    row("sent",c.id,c.toX,c.toY)
end
