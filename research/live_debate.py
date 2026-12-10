"""Balanced live panel with a separate function call for tool selection."""
import re

from research.agents import LENSES, SPEAKING, TASK, check_claim, risk_label
from research.live_tools import DESCRIPTION, FEATURES, MONEY


ARGUMENTS = {"name":{"type":"string","enum":list(DESCRIPTION)},
             "metric":{"type":"string","enum":["", *sorted(MONEY), *FEATURES]},
             "quarters_back":{"type":"integer"}, "question":{"type":"string"}}
def select_schema(menu):
    arguments = {**ARGUMENTS, "name":{"type":"string","enum":list(menu)}}
    return {"name":"request_analysis", "description":"Request one to three pieces of evidence",
            "parameters":{"type":"object","additionalProperties":False,
                          "properties":{"requests":{"type":"array","items":{
                              "type":"object","additionalProperties":False,
                              "properties":arguments,"required":list(arguments)}}},
                          "required":["requests"]}}


SELECT = select_schema(DESCRIPTION)


ROLE_OPENING_TOOLS = {
    "Profitability": ("get_trend",),
    "Cash Flow & Debt": ("forecast", "distress_score"),
    "Industry": ("compare_to_peers",),
    "Filing Narrative": ("search_filing", "filing_tone"),
}


def grounded_turn(call, tools, arm, role, round_number, instruction, context, brief=False):
    required = ROLE_OPENING_TOOLS.get(role, ()) if round_number == 1 else ()
    menu = getattr(tools, "tool_menu", DESCRIPTION)
    if role == "moderator" and "model_score" in menu:
        required = ("model_score",)
    peer_metrics = [metric for metric in FEATURES if metric in tools.peers]
    data = {"tools":menu, "available_peer_metrics": peer_metrics,
            "required_tools":list(required), **context}
    selection = ("Choose one to three analysis requests suited to your task. Call request_analysis. "
                 "Include every required tool exactly once. Forecast accepts operating_cash_flow or revenue. "
                 "For compare_to_peers choose only from available_peer_metrics. "
                 "Use empty arguments for unused fields. " + instruction)
    schema = SELECT if menu is DESCRIPTION else select_schema(menu)
    plan = call(arm, role, round_number, selection, data, tool=schema)
    requests = plan["requests"][:3]
    if not set(required) <= {item["name"] for item in requests}:
        plan = call(arm, role, round_number,
                    selection + " The previous selection omitted required tools.", data, tool=schema)
        requests = plan["requests"][:3]
    if role == "moderator" and "model_score" in required and \
            "model_score" not in {item["name"] for item in requests}:
        # The tested score anchors the verdict; add it rather than failing the debate.
        requests = [dict(name="model_score", metric="", quarters_back=0, question="")] + requests[:2]
    if not requests or not set(required) <= {item["name"] for item in requests}:
        raise ValueError(f"{role} did not request the required analysis")
    start = len(tools.log)
    evidence = [tools.ask(**item) for item in requests[:3]]
    length = "20–30 words in 2 short sentences" if brief else "60–70 words in 4–5 short sentences"
    prompt = (TASK + " " + SPEAKING.replace("25–45 words in 2–3 short sentences", length) + " "
              "Every factual number must be copied from your analysis results, with the same units. "
              "The only separate number is your judgment, risk_percent. Do not calculate numbers. "
              + ("Start with one concrete fact from your analysis results and what it means, "
                 "then give your chance of trouble. " if brief and role in LENSES else "")
              + instruction)
    data = {**context, "analysis_results":evidence}
    answer = call(arm, role, round_number, prompt, data)
    count = len(answer["say"].split())
    high, low = (40, 15) if brief else (90, 50)
    if count > high or (role in LENSES and count < low):
        correction = (f" Too long, cut to {high - 10} words." if count > high else
                      f" Too short. Explain the one point clearly in {low} to {high - 10} words.")
        answer = call(arm, role, round_number, prompt + correction, data)
    return answer, tools.log[start:]


def live_panel(call, tools, announce, speak, brief=False):
    """brief=True is the ~2-minute stage version: opening, then a rebuttal-and-final-vote round."""
    roles = list(LENSES)
    turn_count = dict.fromkeys(roles, 0)
    words = dict.fromkeys(roles, 0)
    rounds = []
    phases = ((1, "opening"), (3, "final vote, answering one colleague")) if brief else (
        (1, "opening"), (2, "rebuttal"), (3, "vote"))
    for step, (index, purpose) in enumerate(phases):
        answers = {}
        order = roles[step:] + roles[:step]
        for role in order:
            previous = rounds[-1] if rounds else {}
            target = (max((peer for peer in previous if peer != role),
                          key=lambda peer: abs(previous[peer]["p"] - previous[role]["p"]))
                      if previous else None)
            context = {}
            instruction = f"You are {role}, focused on {LENSES[role]}. Give your {purpose}."
            if target:
                assert turn_count[role] == min(turn_count.values())
                context = {"colleague":target,"their_claims":previous[target]["claims"],
                           "their_risk_percent":previous[target]["risk_percent"],
                           "your_previous_risk_percent":previous[role]["risk_percent"]}
                if not brief:
                    announce(role, purpose, context)
                instruction += (f" Address {target} and answer one specific point. "
                                "Say why your vote stays the same or changes.")
            answer, calls = grounded_turn(call, tools, "live", role, index, instruction, context, brief)
            answers[role] = answer
            turn_count[role] += 1
            words[role] += len(answer["say"].split())
            speak(role, index, answer, calls)
        rounds.append(answers)
    first, rebuttal, final = (rounds[0], None, rounds[1]) if brief else rounds
    model = getattr(tools, "model", None)
    if model:
        percent = round(model["score"] * 100)
        opening = f"Our tested model gives a {percent}% chance of trouble."
        panel = round(100 * sum(a["p"] for a in final.values()) / len(final))
        gap = ("much higher than" if panel - percent >= 15 else "much lower than" if percent - panel >= 15
               else "close to")
        anchor = (f"The tested model's chance of trouble is exactly {percent}%. The panel's average final "
                  f"vote is {panel}%, which is {gap} the model. Begin say with exactly: '{opening}' "
                  f"Then say plainly that the panel's average of {panel}% is {gap} the model, and give "
                  f"one reason from the panel's claims. Set risk_percent to {percent}. ")
    else:
        anchor = ""
    verdict, calls = grounded_turn(
        call, tools, "live", "moderator", 4,
        anchor + ("Deliver the deciding verdict in plain words: where the panel differed, your risk vote "
         "and one thing to watch next." if brief else
         "Deliver the deciding verdict in plain words. Summarize where the panel differed, "
         "which argument changed your mind and why, your risk vote and what to watch next."),
        {"votes":{role:{"risk_percent":a["risk_percent"], "claims":a["claims"]}
                  for role, a in final.items()}}, brief)
    if model:
        # The tested model makes the prediction; the moderator explains it.
        verdict["p"] = model["score"]
        if "risk_percent" in verdict:
            verdict["risk_percent"] = percent
        say = verdict["say"].strip()
        if not say.startswith(opening):
            sentences = re.split(r"(?<=[.!?])\s+", say)
            if sentences and "model" in sentences[0].casefold():
                sentences = sentences[1:]
            verdict["say"] = " ".join([opening, *sentences])
    speak("moderator", 4, verdict, calls)
    verdict["label"] = risk_label(verdict["p"])
    return {"arms":{"E":{"p":sum(a["p"] for a in first.values()) / 4}, "D":verdict},
            "round_one":first,"round_two":final,"rebuttals":rebuttal,
            "referee":{role:[check_claim(claim,tools.evidence) for claim in answer["claims"]]
                       for role, answer in first.items()},"turn_counts":turn_count,"word_counts":words}


def grounded_research(call, tools):
    """Candidate research protocol. Both single-agent controls get the same tool menu."""
    singles = {}
    for arm, instruction in (
        ("B", "Start with the company's financial metrics."),
        ("C", "Start with a management disclosure when one is useful."),
    ):
        singles[arm], _ = grounded_turn(
            call, tools, arm, "single", 1, "Independently assess this company's risk. " + instruction, {},
        )
        singles[arm]["label"] = risk_label(singles[arm]["p"])
    outcome = live_panel(call, tools, announce=lambda *args:None, speak=lambda *args:None)
    outcome["arms"].update(singles)
    outcome["tool_evidence"] = tools.evidence
    outcome["tool_calls"] = tools.log
    return outcome
