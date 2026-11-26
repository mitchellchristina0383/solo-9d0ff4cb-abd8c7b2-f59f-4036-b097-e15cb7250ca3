"""双层缓存代理 TieredCacheDemo 与 /demo/tiered/* HTTP 接口测试。

重点覆盖任务要求的几个关键情形：
- 有效副本就地命中（外层命中 / 内层命中）；
- 过期带本层构建号核验：相同 304、不同/无副本 200；
- 内层收到源站答复后按自身 TTL 重新计时；
- 源站对内层 304 但外层版本不同时，内层必须给外层完整 200；
- 外层写入/续期有效期 = min(外层 TTL, 内层答复剩余)；
- 每次查询至多回源一次。
"""

import pytest

from app.replay import TieredCacheDemo


class TestTieredSemantics:
    def test_first_outer_query_fetches_through_both_layers(self):
        demo = TieredCacheDemo(outer_ttl=10, inner_ttl=30)
        r = demo.query_outer()
        assert r["answer_version"] == "build-1"
        assert r["origin_calls"] == 1
        assert r["outer_action"] == "write_200"
        assert r["inner_answer_status"] == 200
        assert r["origin_status"] == 200
        snap = r["snapshot"]
        assert snap["outer"]["state"] == "fresh"
        assert snap["inner"]["state"] == "fresh"
        # 首次写入时内层剩余=30，外层 min(10,30)=10。
        assert snap["inner"]["effective_ttl"] == 30
        assert snap["outer"]["effective_ttl"] == 10
        assert snap["outer"]["remaining"] == 10

    def test_outer_fresh_copy_answers_in_place(self):
        demo = TieredCacheDemo()
        demo.query_outer()
        demo.deploy("build-2")  # 源站换版，但外层仍有效
        r = demo.query_outer()
        assert r["outer_action"] == "fresh_hit"
        assert r["answer_version"] == "build-1"  # 值班员读到旧构建号
        assert r["inner_reached"] is False
        assert r["origin_calls"] == 0
        assert r["origin_status"] is None
        codes = [row["code"] for row in r["rows"]]
        assert "outer_fresh_hit" in codes
        assert "hop_outer_inner_skipped" in codes
        assert "hop_inner_origin_skipped" in codes

    def test_outer_expired_inner_fresh_same_version_gives_304(self):
        demo = TieredCacheDemo(outer_ttl=10, inner_ttl=30)
        demo.query_outer()
        demo.deploy("build-2")
        demo.advance(10)  # 外层到边界过期，内层还剩 20s 有效
        r = demo.query_outer()
        # 旧构建号改在“内层”命中：外→内 304，不回源。
        assert r["outer_action"] == "renew_304"
        assert r["inner_before"] == "fresh"
        assert r["inner_answer_status"] == 304
        assert r["origin_status"] is None
        assert r["origin_calls"] == 0
        snap = r["snapshot"]
        # min(10, 20) = 10
        assert snap["outer"]["effective_ttl"] == 10
        assert snap["outer"]["remaining"] == 10
        assert snap["inner"]["remaining"] == 20

    def test_inner_near_expiry_shortens_outer_ttl(self):
        demo = TieredCacheDemo(outer_ttl=10, inner_ttl=30)
        demo.query_inner()       # 先直查内层，t=0 写入，TTL=30
        demo.advance(26)         # 内层仅剩 4s —— “内层快到期”
        snap = demo.snapshot()
        assert snap["inner"]["state"] == "fresh"
        assert snap["inner"]["remaining"] == 4

        r = demo.query_outer()   # 外层无副本，内层有效
        assert r["origin_calls"] == 0
        assert r["inner_before"] == "fresh"
        assert r["inner_answer_status"] == 200
        assert r["outer_action"] == "write_200"
        # 外层寿命被钳为 min(10, 4) = 4s。
        assert r["snapshot"]["outer"]["effective_ttl"] == 4
        assert r["snapshot"]["outer"]["remaining"] == 4

        demo.advance(3)
        assert demo.snapshot()["outer"]["remaining"] == 1
        assert demo.snapshot()["inner"]["remaining"] == 1

    def test_boundary_expiry_then_double_304_renews_both(self):
        demo = TieredCacheDemo(outer_ttl=10, inner_ttl=30)
        demo.query_outer()
        demo.advance(30)  # 外层 t=10 已过期；内层 t=30 边界过期
        r = demo.query_outer()
        assert r["inner_before"] == "expired"
        assert r["origin_status"] == 304          # 内层 build-1 与源站一致
        assert r["inner_answer_status"] == 304    # 外层也持有 build-1
        assert r["outer_action"] == "renew_304"
        assert r["origin_calls"] == 1
        snap = r["snapshot"]
        assert snap["inner"]["remaining"] == 30   # 内层按自身 TTL 重新计时
        assert snap["outer"]["effective_ttl"] == 10  # min(10, 30)

    def test_two_layers_differ_origin_304_but_inner_must_return_full_200(self):
        demo = TieredCacheDemo(outer_ttl=10, inner_ttl=30)
        demo.query_outer()            # 两层都是 build-1
        demo.deploy("build-2")
        demo.advance(30)
        ri = demo.query_inner()       # 内层过期回源，拿到 build-2
        assert ri["origin_status"] == 200
        snap = demo.snapshot()
        assert snap["inner"]["version"] == "build-2"
        assert snap["outer"]["version"] == "build-1"  # 两层版本不同

        demo.advance(30)              # 内层再次过期（外层早已过期）
        r = demo.query_outer()
        # 内层持 build-2 核验，源站仍是 build-2 → 源站 304。
        assert r["origin_status"] == 304
        # 但外层持 build-1，与内层 build-2 不同 → 内层必须给外层完整 200。
        assert r["inner_answer_status"] == 200
        assert r["outer_action"] == "write_200"
        assert r["answer_version"] == "build-2"
        assert r["origin_calls"] == 1  # 一次查询至多回源一次

        hop = next(row for row in r["rows"] if row["code"] == "hop_outer_inner")
        assert hop["status"] == 200
        assert "304" in hop["detail"] and "不同" in hop["detail"]

    def test_direct_inner_query_fresh_hit_does_not_reorigin(self):
        demo = TieredCacheDemo(inner_ttl=30)
        first = demo.query_inner()
        assert first["inner_action"] == "origin_200"
        assert first["origin_calls"] == 1
        demo.advance(10)
        second = demo.query_inner()  # 无条件直查，但副本有效 → 200 缓存
        assert second["inner_action"] == "fresh_hit"
        assert second["origin_calls"] == 0
        assert second["answer_version"] == "build-1"

    def test_direct_inner_expired_revalidates_with_own_build(self):
        demo = TieredCacheDemo(inner_ttl=30)
        demo.query_inner()
        demo.advance(30)
        r = demo.query_inner()
        assert r["origin_status"] == 304
        assert r["inner_action"] == "origin_304"
        assert r["snapshot"]["inner"]["remaining"] == 30

    def test_every_query_fetches_origin_at_most_once(self):
        demo = TieredCacheDemo(outer_ttl=3, inner_ttl=7)
        demo.query_outer()
        for tick in range(1, 40):
            demo.advance(1)
            if tick % 5 == 0:
                demo.deploy(f"build-{tick}")
            r1 = demo.query_outer()
            assert r1["origin_calls"] <= 1
            r2 = demo.query_inner()
            assert r2["origin_calls"] <= 1

    def test_invalid_ttl_rejected(self):
        with pytest.raises(Exception):
            TieredCacheDemo(outer_ttl=0, inner_ttl=30)
        with pytest.raises(Exception):
            TieredCacheDemo(outer_ttl=10, inner_ttl=-2)


@pytest.fixture()
def client():
    from app import create_app

    app = create_app()
    app.config["TESTING"] = True
    return app.test_client()


class TestTieredHTTP:
    def test_state_endpoint(self, client):
        r = client.get("/demo/tiered/state")
        assert r.status_code == 200
        d = r.get_json()
        assert d["ok"] is True
        assert d["clock"] == 0
        assert set(d["outer"]) >= {"state", "version", "remaining", "configured_ttl"}
        assert set(d["inner"]) >= {"state", "version", "remaining", "configured_ttl"}

    def test_reset_deploy_advance_and_outer_query(self, client):
        r = client.post("/demo/tiered/reset",
                        data={"outer_ttl": "10", "inner_ttl": "30",
                              "initial_version": "build-1"})
        assert r.status_code == 200
        client.post("/demo/tiered/deploy", data={"version": "build-9"})
        d = client.get("/demo/tiered/query?target=outer").get_json()
        assert d["result"]["answer_version"] == "build-9"
        assert d["outer"]["version"] == "build-9"

    def test_http_full_required_scenarios(self, client):
        client.post("/demo/tiered/reset",
                    data={"outer_ttl": "10", "inner_ttl": "30"})
        # 场景一：内层快到期钳短外层 TTL。
        client.get("/demo/tiered/query?target=inner")
        client.post("/demo/tiered/advance", data={"seconds": "26"})
        d = client.get("/demo/tiered/query?target=outer").get_json()
        assert d["inner"]["remaining"] == 4
        assert d["outer"]["effective_ttl"] == 4

        # 重置后走场景二：两层版本不同 + 304 穿透规则。
        client.post("/demo/tiered/reset",
                    data={"outer_ttl": "10", "inner_ttl": "30"})
        client.get("/demo/tiered/query?target=outer")
        client.post("/demo/tiered/deploy", data={"version": "build-2"})
        client.post("/demo/tiered/advance", data={"seconds": "30"})
        client.get("/demo/tiered/query?target=inner")
        client.post("/demo/tiered/advance", data={"seconds": "30"})
        d = client.get("/demo/tiered/query?target=outer").get_json()
        assert d["result"]["origin_status"] == 304
        assert d["result"]["inner_answer_status"] == 200
        assert d["result"]["origin_calls"] == 1

    def test_invalid_target_returns_400_json(self, client):
        r = client.get("/demo/tiered/query?target=bogus")
        assert r.status_code == 400
        assert "target" in r.get_json()["error"]

    def test_invalid_ttl_returns_400_json(self, client):
        r = client.post("/demo/tiered/reset", data={"outer_ttl": "0"})
        assert r.status_code == 400
        assert "TTL" in r.get_json()["error"]

    def test_page_contains_tiered_demo(self, client):
        html = client.get("/").data.decode("utf-8")
        assert "双层代理演示区" in html
        assert "/demo/tiered/query" in html
        assert "t-query-outer" in html and "t-query-inner" in html
