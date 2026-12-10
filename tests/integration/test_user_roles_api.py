"""Role templates supply defaults; users.role stores the template public id."""

from __future__ import annotations

from tests.support.auth import TEST_PASSWORD, bearer, login


async def test_builtin_roles_invite_reads_role_at_redeem(env):
    c, _srv, auth = env
    listed = await c.get("/api/users/roles", headers=auth)
    assert listed.status_code == 200, listed.text
    by_id = {row["user_role_id"]: row for row in listed.json()}
    assert by_id["admin"]["deletable"] is False
    assert by_id["admin"]["immutable"] is True
    assert by_id["admin"]["policies"] == []
    assert by_id["admin"]["system_role"] == "admin"
    assert by_id["user"]["deletable"] is False
    assert "channels" in by_id["user"]["permissions"]
    assert by_id["user"]["policies"] == []

    denied = await c.delete("/api/users/roles/admin", headers=auth)
    assert denied.status_code == 403
    denied_user = await c.delete("/api/users/roles/user", headers=auth)
    assert denied_user.status_code == 403

    created = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "分析师",
            "description": "只读分析工作",
            "permissions": ["browser"],
            "policies": [{"name": "token_quota", "value": "1000"}],
        },
    )
    assert created.status_code == 201, created.text
    role = created.json()
    assert role["description"] == "只读分析工作"
    assert role["policies"] == [{"name": "token_quota", "value": "1000"}]
    assert role["workspace_root_dir"] is None
    assert role["max_agents"] is None

    user = await c.post(
        "/api/users",
        headers=auth,
        json={
            "username": "carol",
            "password": "TestPass12",
            "role": role["user_role_id"],
            "permissions": ["browser"],
            "role_name": "分析师",
            "token_quota": 1000,
        },
    )
    assert user.status_code == 201, user.text
    assert user.json()["role"] == role["user_role_id"]
    assert user.json()["role_name"] == "分析师"
    assert "user_role_id" not in user.json()
    uid = user.json()["id"]

    renamed = await c.patch(
        f"/api/users/roles/{role['user_role_id']}",
        headers=auth,
        json={
            "user_role_name": "分析",
            "permissions": ["desktop"],
            "policies": [{"name": "token_quota", "value": "5"}],
        },
    )
    assert renamed.status_code == 200, renamed.text
    synced = await c.get(f"/api/users/{uid}", headers=auth)
    assert synced.json()["role_name"] == "分析"
    assert synced.json()["permissions"] == ["desktop"]
    assert synced.json()["token_quota"] == 5

    # Still assigned — delete must be refused.
    blocked = await c.delete(f"/api/users/roles/{role['user_role_id']}", headers=auth)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"]["code"] == "USER_ROLE_IN_USE"

    # Switch to built-in user (clears template policies), then delete template.
    reassigned = await c.patch(
        f"/api/users/{uid}",
        headers=auth,
        json={"role": "user"},
    )
    assert reassigned.status_code == 200, reassigned.text
    assert reassigned.json()["role"] == "user"
    assert reassigned.json()["token_quota"] is None

    deleted = await c.delete(f"/api/users/roles/{role['user_role_id']}", headers=auth)
    assert deleted.status_code == 204

    invite = await c.post(
        "/api/users/invites",
        headers=auth,
        json={"role": "user", "note": "later"},
    )
    assert invite.status_code == 201, invite.text
    assert invite.json()["role_name"] == "用户"
    assert invite.json()["role"] == "user"
    assert "user_role_id" not in invite.json()
    assert "system_role" not in invite.json()

    patched = await c.patch(
        "/api/users/roles/user",
        headers=auth,
        json={"user_role_name": "普通用户", "permissions": ["browser"]},
    )
    assert patched.status_code == 200, patched.text

    redeem = await c.post(
        "/api/auth/invite/redeem",
        json={
            "code": invite.json()["code"],
            "username": "invited_one",
            "password": "InvitePass12",
        },
    )
    assert redeem.status_code == 200, redeem.text
    assert redeem.json()["user"]["role"] == "user"
    assert redeem.json()["user"]["permissions"] == ["browser"]

    invited = await c.get("/api/users", headers=auth)
    row = next(item for item in invited.json() if item["username"] == "invited_one")
    assert row["role"] == "user"
    assert row["role_name"] == "普通用户"
    assert row["permissions"] == ["browser"]

    me = await c.get("/api/auth/me", headers=auth)
    admin_id = me.json()["id"]
    admin_row = next(item for item in invited.json() if item["id"] == admin_id)
    assert admin_row["role"] == "admin"
    assert admin_row["role_name"] == "管理员"


async def test_role_patch_without_policies_keeps_existing_policies(env):
    c, _srv, auth = env
    created = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "限额",
            "permissions": ["browser"],
            "policies": [
                {"name": "token_quota", "value": "1000"},
                {"name": "max_agents", "value": "3"},
            ],
        },
    )
    assert created.status_code == 201, created.text
    role_id = created.json()["user_role_id"]

    patched = await c.patch(
        f"/api/users/roles/{role_id}",
        headers=auth,
        json={"permissions": ["desktop"]},
    )
    assert patched.status_code == 200, patched.text
    names = {item["name"]: item["value"] for item in patched.json()["policies"]}
    assert names == {"token_quota": "1000", "max_agents": "3"}


async def test_redeem_fails_when_named_role_is_gone(env):
    c, _srv, auth = env
    created = await c.post(
        "/api/users/roles",
        headers=auth,
        json={"user_role_name": "临时", "permissions": ["browser"]},
    )
    assert created.status_code == 201, created.text
    role_id = created.json()["user_role_id"]
    invite = await c.post(
        "/api/users/invites",
        headers=auth,
        json={"role": role_id},
    )
    assert invite.status_code == 201, invite.text
    deleted = await c.delete(f"/api/users/roles/{role_id}", headers=auth)
    assert deleted.status_code == 204, deleted.text

    redeem = await c.post(
        "/api/auth/invite/redeem",
        json={
            "code": invite.json()["code"],
            "username": "missing_role",
            "password": "InvitePass12",
        },
    )
    assert redeem.status_code == 409, redeem.text
    assert redeem.json()["error"]["code"] == "INVITE_ROLE_MISSING"
    listed = await c.get("/api/users", headers=auth)
    assert all(item["username"] != "missing_role" for item in listed.json())


async def test_non_admin_cannot_grant_administrator(env):
    c, srv, auth = env
    created = await c.post(
        "/api/users",
        headers=auth,
        json={
            "username": "clerk",
            "password": TEST_PASSWORD,
            "role": "user",
            "permissions": ["users"],
        },
    )
    assert created.status_code == 201, created.text
    clerk = bearer(await login(c, username="clerk", password=TEST_PASSWORD))

    denied_user = await c.post(
        "/api/users",
        headers=clerk,
        json={"username": "boss", "password": TEST_PASSWORD, "role": "admin"},
    )
    assert denied_user.status_code == 403, denied_user.text

    denied_invite = await c.post(
        "/api/users/invites",
        headers=clerk,
        json={"role": "admin"},
    )
    assert denied_invite.status_code == 403, denied_invite.text

    role = await c.post(
        "/api/users/roles",
        headers=auth,
        json={"user_role_name": "Browser access", "permissions": ["browser"]},
    )
    assert role.status_code == 201, role.text
    browser_role_id = role.json()["user_role_id"]
    for role_id in ("admin", browser_role_id, None):
        invited = await c.post("/api/users/invites", headers=auth, json={"role": role_id})
        assert invited.status_code == 201, invited.text
        path = f"/api/users/invites/{invited.json()['id']}"
        if role_id == browser_role_id:
            # Legacy invitations stored the role name only.
            with srv.services.db.transaction() as conn:
                conn.execute(
                    "UPDATE user_invites SET role = NULL WHERE id = ?", (invited.json()["id"],)
                )
        disabled = await c.patch(path, headers=clerk, json={"enabled": False})
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["status"] == "disabled"

        reenabled = await c.patch(path, headers=clerk, json={"enabled": True})
        assert reenabled.status_code == (200 if role_id is None else 403), reenabled.text
        admin_enabled = await c.patch(path, headers=auth, json={"enabled": True})
        assert admin_enabled.status_code == 200, admin_enabled.text
        assert admin_enabled.json()["status"] == "active"

    target = created.json()["id"]
    denied_patch = await c.patch(
        f"/api/users/{target}",
        headers=clerk,
        json={"role": "admin"},
    )
    assert denied_patch.status_code == 403, denied_patch.text


async def test_role_visible_nav_limits_its_accounts(env):
    c, _srv, auth = env
    created = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "对话成员",
            "permissions": ["knowledge_bases"],
            "policies": [{"name": "visible_nav", "value": "chat,knowledge-bases"}],
        },
    )
    assert created.status_code == 201, created.text
    role_id = created.json()["user_role_id"]
    assert created.json()["visible_nav"] == ["chat", "knowledge-bases"]

    unknown = await c.patch(
        f"/api/users/roles/{role_id}",
        headers=auth,
        json={"policies": [{"name": "visible_nav", "value": "chat,nope"}]},
    )
    assert unknown.status_code == 400, unknown.text

    user = await c.post(
        "/api/users",
        headers=auth,
        json={"username": "dora", "password": TEST_PASSWORD, "role": role_id},
    )
    assert user.status_code == 201, user.text
    dora = bearer(await login(c, username="dora", password=TEST_PASSWORD))

    me = await c.get("/api/auth/me", headers=dora)
    assert me.json()["visible_nav"] == ["chat", "knowledge-bases"]
    # The Experts page is hidden, so the account starts with the default expert.
    agents = await c.get("/api/agents", headers=dora)
    assert len(agents.json()) == 1, agents.text

    admin_me = await c.get("/api/auth/me", headers=auth)
    assert admin_me.json()["visible_nav"] is None

    # The role is read on each request, so one edit reaches every account in it.
    opened = await c.patch(f"/api/users/roles/{role_id}", headers=auth, json={"policies": []})
    assert opened.status_code == 200, opened.text
    assert opened.json()["visible_nav"] is None
    me = await c.get("/api/auth/me", headers=dora)
    assert me.json()["visible_nav"] is None


async def test_role_can_hide_chat(env):
    c, _srv, auth = env
    created = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "只看工作台",
            "permissions": [],
            "policies": [{"name": "visible_nav", "value": "workbench"}],
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["visible_nav"] == ["workbench"]

    user = await c.post(
        "/api/users",
        headers=auth,
        json={
            "username": "wren",
            "password": TEST_PASSWORD,
            "role": created.json()["user_role_id"],
        },
    )
    assert user.status_code == 201, user.text
    wren = bearer(await login(c, username="wren", password=TEST_PASSWORD))
    me = await c.get("/api/auth/me", headers=wren)
    assert me.json()["visible_nav"] == ["workbench"]
    # No chat page to talk in, so no default assistant either.
    agents = await c.get("/api/agents", headers=wren)
    assert agents.json() == [], agents.text


async def test_role_hiding_chat_keeps_the_assistant_for_its_modules(env):
    c, _srv, auth = env
    created = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "只用终端",
            "permissions": ["terminal"],
            "policies": [{"name": "visible_nav", "value": "workbench"}],
        },
    )
    assert created.status_code == 201, created.text
    user = await c.post(
        "/api/users",
        headers=auth,
        json={
            "username": "quinn",
            "password": TEST_PASSWORD,
            "role": created.json()["user_role_id"],
        },
    )
    assert user.status_code == 201, user.text
    quinn = bearer(await login(c, username="quinn", password=TEST_PASSWORD))
    # The terminal runs on an agent, so the account still gets one.
    agents = await c.get("/api/agents", headers=quinn)
    assert len(agents.json()) == 1, agents.text


async def test_role_permission_edits_reach_its_accounts(env):
    c, _srv, auth = env
    created = await c.post(
        "/api/users/roles",
        headers=auth,
        json={"user_role_name": "选剧", "permissions": ["knowledge_bases"]},
    )
    role_id = created.json()["user_role_id"]
    for name in ("erin", "fay"):
        made = await c.post(
            "/api/users",
            headers=auth,
            json={"username": name, "password": TEST_PASSWORD, "role": role_id},
        )
        assert made.status_code == 201, made.text
    fay_id = made.json()["id"]
    # fay also holds a key the role does not give.
    extra = await c.patch(
        f"/api/users/{fay_id}", headers=auth, json={"permissions": ["knowledge_bases", "channels"]}
    )
    assert extra.status_code == 200, extra.text
    outsider = await c.post(
        "/api/users",
        headers=auth,
        json={"username": "gus", "password": TEST_PASSWORD, "role": "user"},
    )
    assert outsider.status_code == 201, outsider.text
    erin = bearer(await login(c, username="erin", password=TEST_PASSWORD))
    fay = bearer(await login(c, username="fay", password=TEST_PASSWORD))
    gus = bearer(await login(c, username="gus", password=TEST_PASSWORD))
    assert (await c.get("/api/seo/projects", headers=erin)).status_code == 403

    added = await c.patch(
        f"/api/users/roles/{role_id}",
        headers=auth,
        json={"permissions": ["knowledge_bases", "seo"]},
    )
    assert added.status_code == 200, added.text
    # Signed-in accounts get the new key without logging in again.
    assert (await c.get("/api/seo/projects", headers=erin)).status_code == 200
    assert "seo" in (await c.get("/api/auth/me", headers=erin)).json()["permissions"]
    assert "seo" not in (await c.get("/api/auth/me", headers=gus)).json()["permissions"]

    await c.patch(f"/api/users/roles/{role_id}", headers=auth, json={"permissions": ["seo"]})
    assert sorted((await c.get("/api/auth/me", headers=fay)).json()["permissions"]) == [
        "channels",
        "seo",
    ]
    assert (await c.get("/api/auth/me", headers=erin)).json()["permissions"] == ["seo"]


async def test_role_limit_edits_reach_its_accounts_but_keep_their_own_limits(env):
    c, _srv, auth = env
    role = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "限额",
            "permissions": [],
            "policies": [
                {"name": "token_quota", "value": "1000"},
                {"name": "max_agents", "value": "3"},
            ],
        },
    )
    assert role.status_code == 201, role.text
    role_id = role.json()["user_role_id"]
    made = await c.post(
        "/api/users",
        headers=auth,
        json={"username": "hal", "password": TEST_PASSWORD, "role": role_id},
    )
    assert made.status_code == 201, made.text
    uid = made.json()["id"]
    own = await c.patch(f"/api/users/{uid}", headers=auth, json={"token_quota": 50})
    assert own.status_code == 200, own.text

    edited = await c.patch(
        f"/api/users/roles/{role_id}",
        headers=auth,
        json={
            "policies": [
                {"name": "token_quota", "value": "1000"},
                {"name": "max_agents", "value": "5"},
            ]
        },
    )
    assert edited.status_code == 200, edited.text
    row = (await c.get(f"/api/users/{uid}", headers=auth)).json()
    # The changed limit reaches the account; the one the role kept stays the account's own.
    assert row["max_agents"] == 5
    assert row["token_quota"] == 50


async def test_role_hidden_expert_tabs_reach_its_accounts(env):
    c, _srv, auth = env
    created = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "选剧成员",
            "policies": [{"name": "hidden_expert_tabs", "value": "teams,library,market"}],
        },
    )
    assert created.status_code == 201, created.text
    role_id = created.json()["user_role_id"]
    assert created.json()["hidden_expert_tabs"] == ["teams", "library", "market"]

    unknown = await c.patch(
        f"/api/users/roles/{role_id}",
        headers=auth,
        json={"policies": [{"name": "hidden_expert_tabs", "value": "library,my"}]},
    )
    assert unknown.status_code == 400, unknown.text

    user = await c.post(
        "/api/users",
        headers=auth,
        json={"username": "erin", "password": TEST_PASSWORD, "role": role_id},
    )
    assert user.status_code == 201, user.text
    erin = bearer(await login(c, username="erin", password=TEST_PASSWORD))

    me = await c.get("/api/auth/me", headers=erin)
    assert me.json()["hidden_expert_tabs"] == ["teams", "library", "market"]
    # Hidden in the dashboard only: the templates behind the tabs still answer.
    library = await c.get("/api/experts", headers=erin)
    assert library.status_code == 200, library.text

    admin_me = await c.get("/api/auth/me", headers=auth)
    assert admin_me.json()["hidden_expert_tabs"] == []

    # The role is read on each request, so one edit reaches every account in it.
    opened = await c.patch(f"/api/users/roles/{role_id}", headers=auth, json={"policies": []})
    assert opened.status_code == 200, opened.text
    assert opened.json()["hidden_expert_tabs"] == []
    me = await c.get("/api/auth/me", headers=erin)
    assert me.json()["hidden_expert_tabs"] == []


async def test_role_default_published_expert_reaches_its_accounts(env):
    c, srv, auth = env
    admin_id = (await c.get("/api/auth/me", headers=auth)).json()["id"]
    shared = srv.services.knowledge_repo.create_base(
        owner_user_id=admin_id, name="Shared", shared=True
    )
    source = await c.post(
        "/api/agents/from-expert/default", headers=auth, json={"name": "pick-source"}
    )
    assert source.status_code == 201, source.text
    published = await c.post(
        f"/api/agents/{source.json()['agent_id']}/publish-expert",
        headers=auth,
        json={"name": "选剧专家", "description": "找剧"},
    )
    assert published.status_code == 201, published.text
    expert_id = published.json()["id"]

    async def from_template(headers: dict[str, str]) -> list[dict]:
        agents = await c.get("/api/agents", headers=headers)
        assert agents.status_code == 200, agents.text
        return [row for row in agents.json() if row["published_expert_id"] == expert_id]

    async def account(username: str, role: str) -> tuple[int, dict[str, str]]:
        created = await c.post(
            "/api/users",
            headers=auth,
            json={"username": username, "password": TEST_PASSWORD, "role": role},
        )
        assert created.status_code == 201, created.text
        token = await login(c, username=username, password=TEST_PASSWORD)
        return created.json()["id"], bearer(token)

    base_policy = {"name": "default_knowledge_bases", "value": shared.id}
    role = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "选剧新人",
            "permissions": ["knowledge_bases"],
            "policies": [base_policy],
        },
    )
    assert role.status_code == 201, role.text
    role_id = role.json()["user_role_id"]
    assert role.json()["default_published_experts"] == []
    _, fern = await account("fern", role_id)
    assert await from_template(fern) == []

    # Naming a template also reaches the accounts already in the role.
    policies = [base_policy, {"name": "default_published_expert", "value": expert_id}]
    named = await c.patch(f"/api/users/roles/{role_id}", headers=auth, json={"policies": policies})
    assert named.status_code == 200, named.text
    assert named.json()["default_published_experts"] == [expert_id]
    assert named.json()["default_expert_installed"] == 1
    # The account's profile names the template, so the dashboard can open on that expert.
    fern_me = await c.get("/api/auth/me", headers=fern)
    assert fern_me.json()["default_published_expert"] == expert_id
    admin_me = await c.get("/api/auth/me", headers=auth)
    assert admin_me.json()["default_published_expert"] is None
    installed = await from_template(fern)
    assert [row["name"] for row in installed] == ["选剧专家"]
    # It carries the role's knowledge bases, like the default expert does.
    assert installed[0]["knowledge_base_ids"] == [shared.id]

    # A new account gets it when it is created.
    _, gus = await account("gus", role_id)
    assert len(await from_template(gus)) == 1

    # An invited account gets it next to the default assistant.
    invite = await c.post("/api/users/invites", headers=auth, json={"role": role_id})
    assert invite.status_code == 201, invite.text
    redeem = await c.post(
        "/api/auth/invite/redeem",
        json={"code": invite.json()["code"], "username": "ivy", "password": TEST_PASSWORD},
    )
    assert redeem.status_code == 200, redeem.text
    ivy = bearer(redeem.json()["access_token"])
    ivy_agents = (await c.get("/api/agents", headers=ivy)).json()
    assert sorted(str(row["template_name"]) for row in ivy_agents) == ["None", "general-assistant"]
    assert len(await from_template(ivy)) == 1

    # So does an account moved into the role.
    hal_id, hal = await account("hal", "user")
    assert await from_template(hal) == []
    moved = await c.patch(f"/api/users/{hal_id}", headers=auth, json={"role": role_id})
    assert moved.status_code == 200, moved.text
    assert len(await from_template(hal)) == 1

    # Saving the role again leaves an account that removed its copy alone.
    removed = await c.delete(f"/api/agents/{installed[0]['agent_id']}", headers=fern)
    assert removed.status_code == 204, removed.text
    again = await c.patch(
        f"/api/users/roles/{role_id}",
        headers=auth,
        json={"description": "选剧用", "policies": policies},
    )
    assert again.status_code == 200, again.text
    assert "default_expert_installed" not in again.json()
    assert await from_template(fern) == []
    assert len(await from_template(gus)) == 1

    # A role can name several templates; adding one installs only that one.
    seo_source = await c.post(
        "/api/agents/from-expert/default", headers=auth, json={"name": "seo-source"}
    )
    assert seo_source.status_code == 201, seo_source.text
    second = await c.post(
        f"/api/agents/{seo_source.json()['agent_id']}/publish-expert",
        headers=auth,
        json={"name": "SEO 专家", "description": "SEO"},
    )
    assert second.status_code == 201, second.text
    second_id = second.json()["id"]
    both = [base_policy, {"name": "default_published_expert", "value": f"{expert_id},{second_id}"}]
    added = await c.patch(f"/api/users/roles/{role_id}", headers=auth, json={"policies": both})
    assert added.status_code == 200, added.text
    assert added.json()["default_published_experts"] == [expert_id, second_id]
    assert added.json()["default_expert_installed"] == 4
    fern_agents = (await c.get("/api/agents", headers=fern)).json()
    assert [row["published_expert_id"] for row in fern_agents if row["published_expert_id"]] == [
        second_id
    ]
    assert len(await from_template(gus)) == 1
    # The first template is the one chat opens on.
    fern_me = await c.get("/api/auth/me", headers=fern)
    assert fern_me.json()["default_published_expert"] == expert_id
    swapped = [
        base_policy,
        {"name": "default_published_expert", "value": f"{second_id},{expert_id}"},
    ]
    reordered = await c.patch(
        f"/api/users/roles/{role_id}", headers=auth, json={"policies": swapped}
    )
    assert reordered.status_code == 200, reordered.text
    assert "default_expert_installed" not in reordered.json()
    fern_me = await c.get("/api/auth/me", headers=fern)
    assert fern_me.json()["default_published_expert"] == second_id


async def test_role_can_turn_off_the_default_assistant(env):
    c, _srv, auth = env
    source = await c.post(
        "/api/agents/from-expert/default", headers=auth, json={"name": "clip-source"}
    )
    assert source.status_code == 201, source.text
    published = await c.post(
        f"/api/agents/{source.json()['agent_id']}/publish-expert",
        headers=auth,
        json={"name": "剪辑专家", "description": "剪片"},
    )
    assert published.status_code == 201, published.text
    expert_id = published.json()["id"]

    bad = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "坏值",
            "permissions": [],
            "policies": [{"name": "default_assistant", "value": "on"}],
        },
    )
    assert bad.status_code == 400, bad.text

    policies = [
        {"name": "default_published_expert", "value": expert_id},
        {"name": "default_assistant", "value": "off"},
    ]
    role = await c.post(
        "/api/users/roles",
        headers=auth,
        json={"user_role_name": "只剪辑", "permissions": [], "policies": policies},
    )
    assert role.status_code == 201, role.text
    role_id = role.json()["user_role_id"]
    assert {"name": "default_assistant", "value": "off"} in role.json()["policies"]

    async def templates(headers: dict[str, str]) -> list[str | None]:
        agents = await c.get("/api/agents", headers=headers)
        assert agents.status_code == 200, agents.text
        return [row["published_expert_id"] for row in agents.json()]

    # An invited account gets only the role's expert, no general assistant.
    invite = await c.post("/api/users/invites", headers=auth, json={"role": role_id})
    assert invite.status_code == 201, invite.text
    redeem = await c.post(
        "/api/auth/invite/redeem",
        json={"code": invite.json()["code"], "username": "otto", "password": TEST_PASSWORD},
    )
    assert redeem.status_code == 200, redeem.text
    assert await templates(bearer(redeem.json()["access_token"])) == [expert_id]

    # So does an account an admin creates in the role.
    created = await c.post(
        "/api/users",
        headers=auth,
        json={"username": "pia", "password": TEST_PASSWORD, "role": role_id},
    )
    assert created.status_code == 201, created.text
    pia = bearer(await login(c, username="pia", password=TEST_PASSWORD))
    assert await templates(pia) == [expert_id]

    # Clearing the switch brings the assistant back for later accounts.
    cleared = await c.patch(
        f"/api/users/roles/{role_id}", headers=auth, json={"policies": policies[:1]}
    )
    assert cleared.status_code == 200, cleared.text
    assert all(p["name"] != "default_assistant" for p in cleared.json()["policies"])
    invite = await c.post("/api/users/invites", headers=auth, json={"role": role_id})
    redeem = await c.post(
        "/api/auth/invite/redeem",
        json={"code": invite.json()["code"], "username": "quill", "password": TEST_PASSWORD},
    )
    assert redeem.status_code == 200, redeem.text
    assert sorted(map(str, await templates(bearer(redeem.json()["access_token"])))) == sorted(
        ["None", expert_id]
    )


async def test_role_default_model_reaches_installed_experts(env):
    c, _srv, auth = env
    source = await c.post(
        "/api/agents/from-expert/default", headers=auth, json={"name": "clip-source"}
    )
    assert source.status_code == 201, source.text
    published = await c.post(
        f"/api/agents/{source.json()['agent_id']}/publish-expert",
        headers=auth,
        json={"name": "剪辑专家", "description": "剪片"},
    )
    assert published.status_code == 201, published.text
    expert_id = published.json()["id"]

    bad = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "坏模型",
            "permissions": [],
            "policies": [{"name": "default_model", "value": "luna"}],
        },
    )
    assert bad.status_code == 400, bad.text

    policies = [
        {"name": "default_published_expert", "value": expert_id},
        {"name": "default_assistant", "value": "off"},
        {"name": "default_model", "value": "azure-luna/gpt-6-luna"},
    ]
    role = await c.post(
        "/api/users/roles",
        headers=auth,
        json={"user_role_name": "内测剪辑", "permissions": [], "policies": policies},
    )
    assert role.status_code == 201, role.text
    assert {"name": "default_model", "value": "azure-luna/gpt-6-luna"} in role.json()["policies"]

    invite = await c.post(
        "/api/users/invites", headers=auth, json={"role": role.json()["user_role_id"]}
    )
    assert invite.status_code == 201, invite.text
    redeem = await c.post(
        "/api/auth/invite/redeem",
        json={"code": invite.json()["code"], "username": "rui", "password": TEST_PASSWORD},
    )
    assert redeem.status_code == 200, redeem.text
    agents = await c.get("/api/agents", headers=bearer(redeem.json()["access_token"]))
    assert agents.status_code == 200, agents.text
    assert [(row["published_expert_id"], row["default_model"]) for row in agents.json()] == [
        (expert_id, "azure-luna/gpt-6-luna")
    ]


async def test_role_default_knowledge_bases_reach_the_first_expert(env):
    c, srv, auth = env
    admin_id = (await c.get("/api/auth/me", headers=auth)).json()["id"]
    repo = srv.services.knowledge_repo
    shared = repo.create_base(owner_user_id=admin_id, name="Shared", shared=True)
    private = repo.create_base(owner_user_id=admin_id, name="Private", shared=False)

    created = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "选剧成员",
            "permissions": ["knowledge_bases"],
            "policies": [
                {"name": "visible_nav", "value": "chat"},
                # A base the account cannot see, or one deleted since, is left out.
                {"name": "default_knowledge_bases", "value": f"{shared.id},{private.id},gone"},
            ],
        },
    )
    assert created.status_code == 201, created.text
    role = created.json()
    assert role["default_knowledge_bases"] == [shared.id, private.id, "gone"]

    user = await c.post(
        "/api/users",
        headers=auth,
        json={"username": "erin", "password": TEST_PASSWORD, "role": role["user_role_id"]},
    )
    assert user.status_code == 201, user.text
    erin = bearer(await login(c, username="erin", password=TEST_PASSWORD))
    agents = (await c.get("/api/agents", headers=erin)).json()
    assert [agent["knowledge_base_ids"] for agent in agents] == [[shared.id]]

    invite = await c.post("/api/users/invites", headers=auth, json={"role": role["user_role_id"]})
    assert invite.status_code == 201, invite.text
    redeem = await c.post(
        "/api/auth/invite/redeem",
        json={"code": invite.json()["code"], "username": "finn", "password": TEST_PASSWORD},
    )
    assert redeem.status_code == 200, redeem.text
    finn = bearer(redeem.json()["access_token"])
    agents = (await c.get("/api/agents", headers=finn)).json()
    assert [agent["knowledge_base_ids"] for agent in agents] == [[shared.id]]

    listed = await c.get("/api/users/roles", headers=auth)
    by_id = {item["user_role_id"]: item for item in listed.json()}
    assert by_id["admin"]["default_knowledge_bases"] == []


_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


async def test_user_and_role_avatars_roundtrip(env):
    c, _srv, auth = env
    me = await c.get("/api/auth/me", headers=auth)
    user_id = me.json()["id"]
    uploaded = await c.post(
        f"/api/users/{user_id}/avatar",
        headers=auth,
        files={"file": ("avatar.png", _PNG, "image/png")},
    )
    assert uploaded.status_code == 201, uploaded.text
    avatar_url = uploaded.json()["avatar_url"]
    assert avatar_url.startswith(f"/api/users/{user_id}/avatar?v=")
    fetched = await c.get(f"/api/users/{user_id}/avatar", headers=auth)
    assert fetched.status_code == 200
    assert fetched.headers["content-type"].startswith("image/png")
    assert fetched.content == _PNG

    role = await c.post(
        "/api/users/roles",
        headers=auth,
        json={"user_role_name": "带头像", "permissions": ["browser"]},
    )
    assert role.status_code == 201, role.text
    role_id = role.json()["user_role_id"]
    role_upload = await c.post(
        f"/api/users/roles/{role_id}/avatar",
        headers=auth,
        files={"file": ("avatar.png", _PNG, "image/png")},
    )
    assert role_upload.status_code == 201, role_upload.text
    listed = await c.get("/api/users/roles", headers=auth)
    saved = next(item for item in listed.json() if item["user_role_id"] == role_id)
    assert saved["avatar_url"].startswith(f"/api/users/roles/{role_id}/avatar?v=")

    chosen = await c.patch(
        f"/api/users/roles/{role_id}",
        headers=auth,
        json={"avatar_icon": "admin"},
    )
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["avatar_icon"] == "admin"
    assert chosen.json()["avatar_url"] is None
    cleared = await c.get(f"/api/users/roles/{role_id}/avatar", headers=auth)
    assert cleared.status_code == 404

    user_icon = await c.patch(
        f"/api/users/{user_id}",
        headers=auth,
        json={"avatar_icon": "curly"},
    )
    assert user_icon.status_code == 200, user_icon.text
    assert user_icon.json()["avatar_icon"] == "curly"
    assert user_icon.json()["avatar_url"] is None
    invalid = await c.patch(
        f"/api/users/{user_id}",
        headers=auth,
        json={"avatar_icon": "Not A Icon"},
    )
    assert invalid.status_code == 400

    removed = await c.delete(f"/api/users/roles/{role_id}", headers=auth)
    assert removed.status_code == 204
    gone = await c.get(f"/api/users/roles/{role_id}/avatar", headers=auth)
    assert gone.status_code == 404


async def test_create_role_accepts_caller_role_id(env):
    c, _srv, auth = env
    created = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_id": "data_analyst",
            "user_role_name": "分析师",
            "permissions": ["browser"],
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["user_role_id"] == "data_analyst"

    middle = await c.post(
        "/api/users/roles",
        headers=auth,
        json={"user_role_id": "a__b", "user_role_name": "双下划线", "permissions": []},
    )
    assert middle.status_code == 201, middle.text
    assert middle.json()["user_role_id"] == "a__b"

    for role_id in ("_analyst", "analyst_", "data-analyst", "data1", "分析"):
        rejected = await c.post(
            "/api/users/roles",
            headers=auth,
            json={
                "user_role_id": role_id,
                "user_role_name": f"无效{role_id}",
                "permissions": [],
            },
        )
        assert rejected.status_code == 400, rejected.text
        assert rejected.json()["error"]["code"] == "USER_ROLE_ID_INVALID"

    taken = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_id": "data_analyst",
            "user_role_name": "另一个分析师",
            "permissions": [],
        },
    )
    assert taken.status_code == 409, taken.text
    assert taken.json()["error"]["code"] == "USER_ROLE_ID_TAKEN"

    builtin = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_id": "admin",
            "user_role_name": "另一个管理员",
            "permissions": [],
        },
    )
    assert builtin.status_code == 409, builtin.text
    assert builtin.json()["error"]["code"] == "USER_ROLE_ID_TAKEN"


async def test_user_manager_cannot_modify_admin_account(env):
    from tests.support.auth import create_user

    c, srv, auth = env
    operator = await create_user(c, auth, username="operator", permissions=["users"])
    admin = srv.services.user_repo.get_by_username("admin")
    assert admin is not None
    prefix = f"/api/users/{admin.id}"
    for method, path, body in (
        ("POST", prefix + "/reset-password", {"new_password": "AuditOnly987"}),
        ("PATCH", prefix, {"disabled": True}),
        ("PATCH", prefix, {"email": "changed@example.com"}),
        ("DELETE", prefix, None),
    ):
        result = await c.request(method, path, headers=operator, json=body)
        assert result.status_code == 403, (path, result.text)
    assert await login(c, username="admin", password=TEST_PASSWORD)


async def test_delegated_manager_batch_protects_admin_and_does_not_grant_template_permissions(env):
    from tests.support.auth import create_user

    c, srv, auth = env
    operator = await create_user(c, auth, username="limited-operator", permissions=["users"])
    await create_user(c, auth, username="managed-user", permissions=[])
    target = srv.services.user_repo.get_by_username("managed-user")
    admin = srv.services.user_repo.get_by_username("admin")
    assert target is not None and admin is not None
    role = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "Provider manager",
            "permissions": ["providers"],
        },
    )
    assert role.status_code == 201, role.text
    denied = await c.patch(
        f"/api/users/{target.id}", headers=operator, json={"role": role.json()["user_role_id"]}
    )
    assert denied.status_code == 403
    result = await c.post(
        "/api/users/batch",
        headers=operator,
        json={"action": "disable", "user_ids": [admin.id, target.id]},
    )
    assert result.status_code == 200, result.text
    assert not srv.user_manager.get_row(admin.id).disabled
    assert srv.user_manager.get_row(target.id).disabled


async def test_role_monthly_budget_reaches_invited_accounts(env):
    c, _srv, auth = env
    bad = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "负预算",
            "permissions": [],
            "policies": [{"name": "monthly_budget_usd", "value": "-1"}],
        },
    )
    assert bad.status_code == 400, bad.text
    for junk in ("abc", "Infinity"):
        bad = await c.post(
            "/api/users/roles",
            headers=auth,
            json={
                "user_role_name": f"坏预算{junk}",
                "permissions": [],
                "policies": [{"name": "monthly_budget_usd", "value": junk}],
            },
        )
        assert bad.status_code == 400, bad.text

    role = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "月预算",
            "permissions": [],
            "policies": [{"name": "monthly_budget_usd", "value": "20"}],
        },
    )
    assert role.status_code == 201, role.text
    assert role.json()["monthly_budget_usd"] == 20.0

    invite = await c.post(
        "/api/users/invites", headers=auth, json={"role": role.json()["user_role_id"]}
    )
    assert invite.status_code == 201, invite.text
    redeem = await c.post(
        "/api/auth/invite/redeem",
        json={"code": invite.json()["code"], "username": "budget", "password": TEST_PASSWORD},
    )
    assert redeem.status_code == 200, redeem.text
    users = (await c.get("/api/users", headers=auth)).json()
    rows = users["items"] if isinstance(users, dict) else users
    row = next(u for u in rows if u["username"] == "budget")
    assert row["monthly_budget_usd"] == 20.0

    patched = await c.patch(f"/api/users/{row['id']}", headers=auth, json={"monthly_budget_usd": 5})
    assert patched.status_code == 200, patched.text
    users = (await c.get("/api/users", headers=auth)).json()
    rows = users["items"] if isinstance(users, dict) else users
    assert next(u for u in rows if u["username"] == "budget")["monthly_budget_usd"] == 5.0


async def test_create_user_bootstraps_selected_expert(env):
    c, _srv, auth = env
    created = await c.post(
        "/api/users",
        headers=auth,
        json={
            "username": "with_expert",
            "password": TEST_PASSWORD,
            "role": "user",
            "create_default_expert": True,
            "expert_template_id": "general-assistant",
        },
    )
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]
    agents = await c.get("/api/agents", headers=auth, params={"scope": "all"})
    assert agents.status_code == 200, agents.text
    owned = [row for row in agents.json() if row["user_id"] == user_id]
    assert len(owned) == 1
    assert owned[0]["template_name"] == "general-assistant"


async def test_create_user_keeps_user_when_expert_template_missing(env):
    c, _srv, auth = env
    created = await c.post(
        "/api/users",
        headers=auth,
        json={
            "username": "no_expert",
            "password": TEST_PASSWORD,
            "role": "user",
            "create_default_expert": True,
            "expert_template_id": "not-a-real-template",
        },
    )
    assert created.status_code == 201, created.text
    listed = await c.get("/api/users", headers=auth)
    assert any(item["username"] == "no_expert" for item in listed.json())
    agents = await c.get("/api/agents", headers=auth, params={"scope": "all"})
    owned = [row for row in agents.json() if row["user_id"] == created.json()["id"]]
    assert owned == []


async def test_allowed_backend_types_limit_expert_create(env):
    c, _srv, auth = env
    created = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "沙箱",
            "permissions": ["browser"],
            "policies": [
                {"name": "allowed_backend_types", "value": "docker,opensandbox,filesystem"},
            ],
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["allowed_backend_types"] == ["filesystem", "docker", "opensandbox"]
    assert created.json()["policies"] == [
        {"name": "allowed_backend_types", "value": "filesystem,docker,opensandbox"},
    ]

    unknown = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "坏类型",
            "permissions": ["browser"],
            "policies": [{"name": "allowed_backend_types", "value": "docker,nope"}],
        },
    )
    assert unknown.status_code == 400, unknown.text

    user = await c.post(
        "/api/users",
        headers=auth,
        json={
            "username": "boxed",
            "password": TEST_PASSWORD,
            "role": created.json()["user_role_id"],
            "create_default_expert": False,
        },
    )
    assert user.status_code == 201, user.text
    assert user.json()["allowed_backend_types"] == ["filesystem", "docker", "opensandbox"]

    token = await login(c, username="boxed", password=TEST_PASSWORD)
    me = await c.get("/api/auth/me", headers=bearer(token))
    assert me.status_code == 200, me.text
    assert me.json()["allowed_backend_types"] == ["filesystem", "docker", "opensandbox"]
    user_auth = bearer(token)

    denied = await c.post(
        "/api/agents",
        headers=user_auth,
        json={
            "name": "host",
            "config": {"backend": {"type": "local_shell", "root_dir": "/", "virtual_mode": True}},
        },
    )
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"]["code"] == "BACKEND_TYPE_NOT_ALLOWED"

    omitted = await c.post(
        "/api/agents",
        headers=user_auth,
        json={"name": "omitted", "config": {}},
    )
    assert omitted.status_code == 403, omitted.text
    assert omitted.json()["error"]["code"] == "BACKEND_TYPE_NOT_ALLOWED"

    created_agent = await c.post(
        "/api/agents",
        headers=user_auth,
        json={
            "name": "files",
            "config": {"backend": {"type": "filesystem", "root_dir": "/", "virtual_mode": True}},
        },
    )
    assert created_agent.status_code == 201, created_agent.text
    agent_id = created_agent.json()["agent_id"]

    kept = await c.patch(
        f"/api/agents/{agent_id}",
        headers=user_auth,
        json={
            "name": "files-renamed",
            "config": {"backend": {"type": "filesystem", "root_dir": "/", "virtual_mode": True}},
        },
    )
    assert kept.status_code == 200, kept.text

    tightened = await c.patch(
        f"/api/users/{user.json()['id']}",
        headers=auth,
        json={"allowed_backend_types": ["docker"]},
    )
    assert tightened.status_code == 200, tightened.text
    assert tightened.json()["allowed_backend_types"] == ["docker"]

    still_kept = await c.patch(
        f"/api/agents/{agent_id}",
        headers=user_auth,
        json={
            "name": "files-kept",
            "config": {"backend": {"type": "filesystem", "root_dir": "/", "virtual_mode": True}},
        },
    )
    assert still_kept.status_code == 200, still_kept.text

    switched = await c.patch(
        f"/api/agents/{agent_id}",
        headers=user_auth,
        json={
            "config": {"backend": {"type": "local_shell", "root_dir": "/", "virtual_mode": True}},
        },
    )
    assert switched.status_code == 403, switched.text
    assert switched.json()["error"]["code"] == "BACKEND_TYPE_NOT_ALLOWED"

    cleared = await c.patch(
        f"/api/users/{user.json()['id']}",
        headers=auth,
        json={"role": "user"},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["allowed_backend_types"] is None
