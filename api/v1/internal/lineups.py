from fastapi import APIRouter, Depends, HTTPException
from services.lineup_service import LineupService
from schemas.lineup import SaveLineupReq, GetLineupsResp, SaveLineupResp, DeleteLineupResp
from api.deps import UserContext, OwnedLineupContext, get_db_user, get_owned_lineup, ensure_team_owned
from db.base import run_db

router = APIRouter(prefix="/lineups", tags=["lineup management"])


@router.get('', response_model=GetLineupsResp)
async def get_lineups(team_id: int, user: UserContext = Depends(get_db_user)):
    return await LineupService.get_lineups(user.user_id, team_id)

@router.put('/save', response_model=SaveLineupResp)
async def save_lineup(req: SaveLineupReq, user: UserContext = Depends(get_db_user)):
    if not await run_db("lineups.ensure_team_owned", ensure_team_owned, req.team_id, user.user_id):
        raise HTTPException(status_code=404, detail="Team not found")
    return await LineupService.save_lineup(user.user_id, req.team_id, req.lineup_info)

@router.delete('/remove', response_model=DeleteLineupResp)
async def remove_lineup(lineup: OwnedLineupContext = Depends(get_owned_lineup)):
    return await LineupService.remove_lineup(lineup.lineup_id)
