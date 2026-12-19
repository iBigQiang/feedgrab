"""付费 X 数据源切换、缓存、凭据及失败行为。只使用模拟响应。"""

import asyncio
import json
from unittest.mock import Mock

import pytest

from feedgrab import config
from feedgrab.fetchers import twitter_api as api
from feedgrab.fetchers import twitter_api_user_tweets as batch
from feedgrab.reader import UniversalReader
from feedgrab.service.settings import SettingsService


@pytest.fixture
def get(monkeypatch):
    monkeypatch.setenv("X_PAID_API", "blipbird")
    monkeypatch.setenv("BLIPBIRD_API_KEY", " new-key ")
    monkeypatch.setenv("TWITTERAPI_IO_KEY", "legacy-key")
    mock = Mock()
    mock.return_value.status_code = 200
    mock.return_value.json.return_value = {"tweets": []}
    monkeypatch.setattr(api.http_client, "get", mock)
    return mock


def test_default_does_not_switch_hosts_when_both_keys_exist(get, monkeypatch):
    monkeypatch.delenv("X_PAID_API")
    monkeypatch.delenv("X_API_PROVIDER", raising=False)
    assert config.x_api_provider() == "graphql"
    api.search_tweets("from:foo")
    assert get.call_args.args[0] == "https://api.twitterapi.io/twitter/tweet/advanced_search"
    assert get.call_args.kwargs["headers"]["X-API-Key"] == "legacy-key"


def test_advanced_search(get):
    assert api.search_tweets("from:foo", "Top", "a+b") == {"tweets": []}
    assert get.call_args.args[0] == "https://api.blipbird.com/twitter/tweet/advanced_search"
    kwargs = get.call_args.kwargs
    assert kwargs["params"] == {"query": "from:foo", "queryType": "Top", "cursor": "a+b"}
    assert kwargs["headers"]["X-API-Key"] == "new-key"
    assert kwargs["allow_redirects"] is False


def test_user_timeline(get):
    payload = {"data": {"tweets": [{"id": "1"}]}, "has_next_page": True, "next_cursor": "p2"}
    get.return_value.json.return_value = payload
    assert api.get_user_last_tweets("foo", "p1", include_replies=True) == payload
    assert get.call_args.args[0] == "https://api.blipbird.com/twitter/user/last_tweets"
    assert get.call_args.kwargs["params"] == {"userName": "foo", "includeReplies": "true", "cursor": "p1"}
    assert get.call_args.kwargs["headers"]["X-API-Key"] == "new-key"


def test_missing_key_never_falls_back(get, monkeypatch):
    monkeypatch.delenv("BLIPBIRD_API_KEY")
    with pytest.raises(RuntimeError, match="BLIPBIRD_API_KEY"):
        api.search_tweets("from:foo")
    get.assert_not_called()


def test_invalid_source_fails_closed(get, monkeypatch):
    monkeypatch.setenv("X_PAID_API", "other")
    with pytest.raises(ValueError, match="X_PAID_API"):
        api.search_tweets("from:foo")
    get.assert_not_called()


@pytest.mark.parametrize("status", [302, 401, 402, 403])
def test_no_retry_or_provider_switch_on_permanent_failure(get, status):
    get.return_value.status_code = status
    with pytest.raises(RuntimeError, match=str(status)):
        api.search_tweets("from:foo")
    get.assert_called_once()


def test_legacy_shutdown_is_actionable(get, monkeypatch):
    monkeypatch.delenv("X_PAID_API")
    get.return_value.status_code = 410
    with pytest.raises(RuntimeError, match="410"):
        api.search_tweets("from:foo")
    get.assert_called_once()


@pytest.mark.parametrize("payload", [{"status": "error"}, {}, {"tweets": None}])
def test_failed_response_does_not_mark_discovery_complete(get, payload, monkeypatch, tmp_path):
    monkeypatch.setattr("feedgrab.utils.dedup.get_index_path", lambda: tmp_path / "index.json")
    get.return_value.json.return_value = payload
    with pytest.raises(RuntimeError):
        batch._discover_tweets_via_search("foo")
    assert not batch._get_cache_path("foo").exists()


def test_cache_and_batch_metadata_follow_source(get, monkeypatch, tmp_path):
    monkeypatch.setattr("feedgrab.utils.dedup.get_index_path", lambda: tmp_path / "index.json")
    path = batch._get_cache_path("FOO")
    record = batch._save_batch_record([], "foo")
    with open(record, encoding="utf-8") as f:
        assert json.load(f)["provider"] == "blipbird"
    monkeypatch.delenv("X_PAID_API")
    assert batch._get_cache_path("FOO").name == ".api_discovery_foo.jsonl"
    assert batch._get_cache_path("FOO") != path


def test_reader_accepts_only_selected_key(get, monkeypatch):
    monkeypatch.setenv("X_USER_TWEETS_ENABLED", "true")
    monkeypatch.setenv("X_API_PROVIDER", "api")
    monkeypatch.delenv("TWITTERAPI_IO_KEY")

    async def fetch(url):
        return {"total": 1, "fetched": 1, "skipped": 0, "failed": 0}

    monkeypatch.setattr(batch, "fetch_api_user_tweets", fetch)
    reader = UniversalReader()
    result = asyncio.run(reader._read_user_tweets("https://x.com/foo"))
    assert "blipbird" in result.content.lower()
    monkeypatch.delenv("BLIPBIRD_API_KEY")
    with pytest.raises(ValueError, match="BLIPBIRD_API_KEY"):
        asyncio.run(reader._read_user_tweets("https://x.com/foo"))


def test_settings_redact_key(get, tmp_path):
    settings = SettingsService(settings_path=tmp_path / "settings.json")
    assert settings.schema().field_map()["BLIPBIRD_API_KEY"].secret
    assert "new-key" not in json.dumps(settings.snapshot().to_dict())


def test_rate_limit_reuses_only_the_selected_host(get, monkeypatch):
    sleep = Mock()
    monkeypatch.setattr(api.time, "sleep", sleep)
    get.side_effect = [Mock(status_code=429), get.return_value]
    assert api.search_tweets("from:foo") == {"tweets": []}
    sleep.assert_called_once_with(api.RETRY_DELAY)
    assert get.call_count == 2
    for call in get.call_args_list:
        assert call.args[0] == "https://api.blipbird.com/twitter/tweet/advanced_search"
        assert call.kwargs["headers"]["X-API-Key"] == "new-key"


def test_key_alone_never_activates_a_different_provider(get, monkeypatch):
    monkeypatch.delenv("X_PAID_API")
    monkeypatch.delenv("TWITTERAPI_IO_KEY")
    assert not config.x_paid_api_key(config.x_paid_api())
    with pytest.raises(RuntimeError, match="X_PAID_API"):
        api.search_tweets("from:foo")
    get.assert_not_called()
