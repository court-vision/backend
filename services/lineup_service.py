import hashlib
import json

from core.logging import get_logger
from schemas.lineup import LineupInfo, SlimGene, SlimPlayer
from schemas.lineup import GetLineupsResp, SaveLineupResp, DeleteLineupResp
from schemas.common import ApiStatus
from db.base import db_operation
from db.models import Lineup, Team


class LineupService:

    @staticmethod
    def serialize_lineup_info(lineup_info) -> str:
        return json.dumps({
            "Timestamp": lineup_info.Timestamp,
            "Improvement": lineup_info.Improvement,
            "Week": lineup_info.Week,
            "StreamingSlots": lineup_info.StreamingSlots,
            "Lineup": [{
                "Day": gene.Day,
                "Additions": [{
                    "Name": player.Name,
                    "AvgPoints": player.AvgPoints,
                    "Team": player.Team
                } for player in gene.Additions],
                "Removals": [{
                    "Name": player.Name,
                    "AvgPoints": player.AvgPoints,
                    "Team": player.Team
                } for player in gene.Removals],
                "Roster": {
                    player: {
                        "Name": gene.Roster[player].Name,
                        "AvgPoints": gene.Roster[player].AvgPoints,
                        "Team": gene.Roster[player].Team
                    } for player in gene.Roster
                }
            } for gene in lineup_info.Lineup]
        })

    @staticmethod
    def generate_lineup_hash(lineup_info) -> str:
        return hashlib.md5(LineupService.serialize_lineup_info(lineup_info).encode('utf-8')).hexdigest()

    @staticmethod
    def deserialize_lineups(lineups: list[tuple]):
        result = []
        for lineup in lineups:
            lineup_id = lineup[0]
            lineup_data = lineup[1] if isinstance(lineup[1], dict) else json.loads(lineup[1])
            result.append(LineupInfo(
                Id=lineup_id,
                Timestamp=lineup_data['Timestamp'],
                Improvement=lineup_data['Improvement'],
                Week=lineup_data['Week'],
                StreamingSlots=lineup_data.get('StreamingSlots', lineup_data.get('Threshold', 0)),
                Lineup=[
                    SlimGene(
                        Day=gene['Day'],
                        Additions=[SlimPlayer(**player) for player in gene['Additions']],
                        Removals=[SlimPlayer(**player) for player in gene['Removals']],
                        Roster={pos: SlimPlayer(**player) for pos, player in gene['Roster'].items()}
                    ) for gene in lineup_data['Lineup']
                ]
            ))
        return result

    @staticmethod
    @db_operation("lineups.list")
    def get_lineups(user_id: int, team_id: int) -> GetLineupsResp:
        try:
            lineups_query = (Lineup
                .select(Lineup.lineup_id, Lineup.lineup_info)
                .join(Team, on=(Lineup.team_id == Team.team_id))
                .where((Team.user_id == user_id) & (Team.team_id == team_id)))

            lineups = list(lineups_query)

            if not lineups:
                return GetLineupsResp(status=ApiStatus.SUCCESS, message="No lineups found", data=None)

            lineup_data = [(lineup.lineup_id, lineup.lineup_info) for lineup in lineups]
            return GetLineupsResp(status=ApiStatus.SUCCESS, message="Lineups fetched successfully", data=LineupService.deserialize_lineups(lineup_data))

        except Exception as e:
            get_logger().exception("get_lineups_failed", team_id=team_id, error=str(e))
            return GetLineupsResp(status=ApiStatus.ERROR, message="Internal server error", data=None)

    @staticmethod
    @db_operation("lineups.save")
    def save_lineup(user_id: int, selected_team: int, lineup_info) -> SaveLineupResp:
        try:
            lineup_hash = LineupService.generate_lineup_hash(lineup_info)

            lineup_exists = (Lineup
                .select()
                .join(Team, on=(Lineup.team_id == Team.team_id))
                .where((Team.user_id == user_id) & (Lineup.lineup_hash == lineup_hash))
                .exists())

            if lineup_exists:
                return SaveLineupResp(status=ApiStatus.ERROR, message="Lineup already exists", error_code="LINEUP_ALREADY_EXISTS")

            Lineup.create(
                team_id=selected_team,
                lineup_info=LineupService.serialize_lineup_info(lineup_info),
                lineup_hash=lineup_hash
            )
            return SaveLineupResp(status=ApiStatus.SUCCESS, message="Lineup saved successfully")

        except Exception as e:
            get_logger().exception("save_lineup_failed", team_id=selected_team, error=str(e))
            return SaveLineupResp(status=ApiStatus.ERROR, message="Failed to save lineup", error_code="INTERNAL_ERROR")

    @staticmethod
    @db_operation("lineups.remove")
    def remove_lineup(lineup_id: int) -> DeleteLineupResp:
        try:
            lineup = Lineup.select().where(Lineup.lineup_id == lineup_id).first()
            if not lineup:
                return DeleteLineupResp(status=ApiStatus.ERROR, message="Lineup not found", error_code="LINEUP_NOT_FOUND")
            lineup.delete_instance()
            return DeleteLineupResp(status=ApiStatus.SUCCESS, message="Lineup deleted successfully")
        except Exception as e:
            get_logger().exception("remove_lineup_failed", lineup_id=lineup_id, error=str(e))
            return DeleteLineupResp(status=ApiStatus.ERROR, message="Failed to delete lineup", error_code="INTERNAL_ERROR")
