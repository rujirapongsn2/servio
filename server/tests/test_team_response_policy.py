from agents import Handoff
import pytest

from app import agent_config, agent_execution, db_config

REFUSAL = "the team cannot help with that topic"


@pytest.fixture(params=["Billing", "Coordinator Agent"])
def team(monkeypatch, request):
    with monkeypatch.context() as imports:
        imports.setattr(db_config, "init_database", lambda: None)
        from app import database

    # Support is listed before Sales and has its own transfer target, so its Handoff Policy is already
    # attached by the time Sales describes it. Billing may share the Coordinator's name.
    billing = request.param
    agents = [
        {"id": 2, "name": "Support", "instructions": "Handle refunds.", "model": "gpt-4o-mini", "tools": [],
         "handoffs": [{"id": 3, "name": billing}]},
        {"id": 1, "name": "Sales", "instructions": "Sell furniture.", "model": "gpt-4o-mini", "tools": [],
         "handoffs": [{"id": 2, "name": "Support"}, {"id": 3, "name": billing}]},
        {"id": 3, "name": billing, "instructions": "Explain invoices.", "model": "gpt-4o-mini", "tools": [], "handoffs": []},
    ]
    members = [{"agent_id": agent["id"], "agent_name": agent["name"], "role": "starting" if agent["id"] == 2 else "member"}
               for agent in agents]
    monkeypatch.setattr(database, "get_all_agents", lambda: agents)
    monkeypatch.setattr(database, "get_team_agent_by_id", lambda team_id: {"id": team_id, "name": "Shop", "members": members})
    monkeypatch.setattr(database, "get_default_team_id", lambda: 1)
    coordinator = agent_config.get_runtime_starting_agent(1)
    return coordinator, {member._servio_resume.name if hasattr(member, "_servio_resume") else member.name: member
                         for member in coordinator.handoffs}, billing


def target(item):
    return item._servio_agent if isinstance(item, Handoff) else item


def tool_name(item):
    return item.tool_name if isinstance(item, Handoff) else Handoff.default_tool_name(item)


def reachable(start):
    seen, pending = {}, [start]
    while pending:
        agent = pending.pop()
        if id(agent) not in seen:
            seen[id(agent)] = agent
            pending.extend(target(item) for item in agent.handoffs)
    return list(seen.values())


def test_every_agent_reaches_a_no_transfer_answerer_without_a_cycle(team):
    coordinator, _, _ = team
    depth = {}

    def longest(agent, path):
        assert id(agent) not in path, f"handoff cycle through {agent.name}"
        if id(agent) not in depth:
            depth[id(agent)] = 1 + max((longest(target(item), path | {id(agent)}) for item in agent.handoffs), default=0)
        return depth[id(agent)]

    assert longest(coordinator, frozenset()) <= 6
    for agent in reachable(coordinator):
        names = [tool_name(item) for item in agent.handoffs]
        assert len(names) == len(set(names)), f"{agent.name} has duplicate transfer tools {names}"


@pytest.mark.parametrize("name", ["Sales", "billing"])
def test_members_that_cannot_reach_every_colleague_reroute_once(team, name):
    coordinator, members, billing = team
    member = members[billing if name == "billing" else name]
    assert REFUSAL not in member.instructions
    assert "Never tell the user that the team cannot help." in member.instructions
    assert agent_config.TEAM_ROUTER_TOOL in member.instructions
    reroute = next(item for item in member.handoffs if isinstance(item, Handoff))
    assert reroute.tool_name == agent_config.TEAM_ROUTER_TOOL
    finals = reroute._servio_agent.handoffs
    assert sorted(final.name for final in finals) == sorted(members)
    for final in finals:
        assert final.handoffs == []
        assert REFUSAL in final.instructions
        assert agent_execution.resumable(final) is members[final.name]
        assert final._servio_check is coordinator._servio_check


def test_fallback_knows_the_team_coverage_before_it_refuses(team):
    _, members, billing = team
    fallback = members["Support"].instructions
    assert REFUSAL in fallback
    for line in ("Sales: Sell furniture.", f"{billing}: Explain invoices.", "Support (default fallback): Handle refunds."):
        assert line in fallback


def test_transfer_targets_are_described_by_their_own_scope(team):
    _, members, _ = team
    sales = members["Sales"].instructions
    description = sales[sales.index("  - Support:"):sales.index("When the user's request is outside your scope")]
    assert description.strip().splitlines()[0] == "- Support: Handle refunds."


def test_members_without_knowledge_are_not_told_to_call_it(team):
    _, members, _ = team
    assert all("Knowledge tool" not in member.instructions for member in members.values())


def test_single_agent_preview_keeps_only_configured_transfers(team, monkeypatch):
    from app import database, workflow_preview
    monkeypatch.setattr(workflow_preview, "protect_tools", lambda agents, captured, check: set())
    _, _, billing = team
    team_row = database.get_team_agent_by_id(1)
    agent, _ = workflow_preview._build(1, team_row, database.get_all_agents(), 1, None)
    assert agent.name == "Sales"
    assert [item.name for item in agent.handoffs] == ["Support", billing]
    assert "Team response policy" not in agent.instructions


def test_messaging_channels_resume_from_the_original_member(team, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app.messaging import handler
    coordinator, members, _ = team
    final = next(item for item in members["Sales"].handoffs if isinstance(item, Handoff))._servio_agent.handoffs[0]

    async def answered_by_copy(agent, history):
        return SimpleNamespace(last_agent=final, final_output="ok", to_input_list=lambda: history)

    monkeypatch.setattr(handler, "get_runtime_starting_agent", lambda team_id: coordinator)
    monkeypatch.setattr(handler, "run_agent", answered_by_copy)
    assert asyncio.run(handler.handle_message("line", "u1", "hello", 1)) == "ok"
    agent = handler._conversations[handler._conversation_key("line", "u1", 1)]["agent"]
    handler.reset_conversation("line", "u1", 1)
    assert agent is final._servio_resume and agent.handoffs
