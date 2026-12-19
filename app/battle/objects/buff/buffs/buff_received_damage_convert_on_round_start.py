from typing import Optional

from battle.objects.buff.buffs.buff_received_damage import BuffReceivedDamage


class BuffReceivedDamageConvertOnRoundStart(BuffReceivedDamage):
    """받는 대미지가 value만큼 바뀌고, 다음 라운드가 시작되면 reference_buff_id
    버프로 바뀐다(같은 부여자, 같은 대상).

    라운드 종료 차감이 전환보다 먼저 돌므로, 다음 라운드 시작까지 남으려면
    "버프" 시트의 지속시간이 2턴 이상이어야 한다."""

    def round_start_conversion(self) -> Optional[str]:
        return self.reference_buff_id
