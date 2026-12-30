"""이 프로세스가 운영과 테스트 중 어느 배포인지 판단한다."""

import os
from urllib.parse import urlparse

_TEST_MASTODON_HOST = "test.xetead.quest"


def is_test_instance() -> bool:
    """MASTODON_API_BASE_URL 호스트로 테스트 배포인지 판단한다. 운영과 테스트가
    같은 스프레드시트를 공유하므로, 갈라야 하는 값과 워크시트를 이것으로 고른다."""
    return urlparse(os.environ.get("MASTODON_API_BASE_URL", "")).hostname == (
        _TEST_MASTODON_HOST
    )
