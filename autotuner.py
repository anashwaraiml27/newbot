"""
VoiceBot Autotuner — Maps quality issues to config.yaml parameter changes
=========================================================================
Reads autotester results and recommends/applies config changes.

Usage:
  python autotuner.py                # Dry-run (show recommendations)
  python autotuner.py --dry-run      # Same as above
  python autotuner.py --apply        # Backup config.yaml and apply changes
"""

import argparse
import json
import os
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

import yaml


# ==========================================
# DATA
# ==========================================

@dataclass
class Recommendation:
    severity: str               # HIGH | MEDIUM | LOW
    issue_category: str         # latency | turn_taking | robotic | flow
    description: str
    config_section: str         # e.g. "vad", "turn_detection", "llm"
    config_key: str             # e.g. "min_silence_duration"
    current_value: object
    recommended_value: object
    rationale: str


# ==========================================
# TUNING ENGINE
# ==========================================

_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.yaml")
_RESULTS_PATH = os.path.join(os.path.dirname(__file__), "autotester_results.json")

# Latency-focused models (faster options)
FAST_LLM_MODELS = {
    "groq": [
        "llama-3.1-8b-instant",        # Fastest
        "llama-3.3-70b-versatile",      # Balanced
    ],
    "openai": [
        "gpt-4o-mini",                  # Fastest
        "gpt-4o",                       # Balanced
    ],
}


def load_config() -> dict:
    try:
        with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        print(f"❌ Config not found: {_CONFIG_PATH}")
        sys.exit(1)


def load_results() -> dict:
    if not os.path.exists(_RESULTS_PATH):
        print(f"❌ Results not found: {_RESULTS_PATH}")
        print("   Run 'python autotester.py' first to generate analysis results.")
        sys.exit(1)
    with open(_RESULTS_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def generate_recommendations(cfg: dict, results: dict) -> list:
    """Generate tuning recommendations based on analysis results."""
    recs = []

    # Get current values
    vad = cfg.get("vad", {})
    td = cfg.get("turn_detection", {})
    llm = cfg.get("llm", {})
    tts = cfg.get("tts", {})
    agent = cfg.get("agent", {})

    # Determine aggregate stats
    if results.get("single_file"):
        report = results["report"]
        avg_latency = report["latency"]["details"].get("avg_ms", 0)
        latency_score = report["latency"]["score"]
        turntaking_score = report["turn_taking"]["score"]
        robotic_score = report["robotic"]["score"]
        flow_score = report["flow"]["score"]
        issues = report.get("issues", [])
    else:
        avg_latency = results.get("avg_latency_ms", 0)
        avg_score = results.get("avg_overall_score", 100)
        # Aggregate from per-call data
        per_call = results.get("per_call", [])
        if per_call:
            latency_score = sum(c["latency_score"] for c in per_call) / len(per_call)
            turntaking_score = sum(c["turntaking_score"] for c in per_call) / len(per_call)
            robotic_score = sum(c["robotic_score"] for c in per_call) / len(per_call)
            flow_score = sum(c["flow_score"] for c in per_call) / len(per_call)
        else:
            latency_score = turntaking_score = robotic_score = flow_score = 50
        issues = []
        for si in results.get("systemic_issues", []):
            cat = si["issue"].split(":")[0]
            issues.append({"category": cat, "severity": "HIGH", "description": si["issue"].split(":", 1)[1]})

    # ==============================
    # LATENCY RECOMMENDATIONS
    # ==============================

    if avg_latency > 1000:
        # Suggest faster LLM model
        provider = llm.get("provider", "groq")
        current_model = llm.get("model", "")
        fast_models = FAST_LLM_MODELS.get(provider, [])

        if fast_models and current_model != fast_models[0]:
            recs.append(Recommendation(
                severity="HIGH",
                issue_category="latency",
                description=f"Average latency {avg_latency}ms — switch to faster LLM",
                config_section="llm",
                config_key="model",
                current_value=current_model,
                recommended_value=fast_models[0],
                rationale=f"Current model '{current_model}' contributes to high latency. "
                          f"'{fast_models[0]}' is significantly faster for inference.",
            ))

        # Enable preemptive generation
        if not td.get("preemptive_generation", False):
            recs.append(Recommendation(
                severity="HIGH",
                issue_category="latency",
                description=f"High latency ({avg_latency}ms) — enable preemptive generation",
                config_section="turn_detection",
                config_key="preemptive_generation",
                current_value=td.get("preemptive_generation", False),
                recommended_value=True,
                rationale="Preemptive generation starts LLM inference before the user finishes speaking, "
                          "significantly reducing perceived latency.",
            ))

    elif avg_latency > 800:
        if not td.get("preemptive_generation", False):
            recs.append(Recommendation(
                severity="MEDIUM",
                issue_category="latency",
                description=f"Latency {avg_latency}ms above 800ms target — enable preemptive generation",
                config_section="turn_detection",
                config_key="preemptive_generation",
                current_value=td.get("preemptive_generation", False),
                recommended_value=True,
                rationale="Preemptive generation can reduce response latency by 200-400ms.",
            ))

    # ==============================
    # TURN-TAKING RECOMMENDATIONS
    # ==============================

    # Check for interruption issues
    has_interruption_issues = any(
        i.get("category") == "turn_taking" and "interrupt" in i.get("description", "").lower()
        for i in issues
    )
    has_deadair_issues = any(
        i.get("category") == "turn_taking" and "dead-air" in i.get("description", "").lower()
        for i in issues
    )
    has_consecutive_user = any(
        i.get("category") == "turn_taking" and "consecutively" in i.get("description", "").lower()
        for i in issues
    )

    current_min_silence = vad.get("min_silence_duration", 0.15)
    current_endpointing = td.get("min_endpointing_delay", 0.2)

    if has_interruption_issues or turntaking_score < 60:
        # Agent is cutting off user — increase silence thresholds
        if current_min_silence < 0.30:
            recs.append(Recommendation(
                severity="HIGH",
                issue_category="turn_taking",
                description="Agent interrupting user — increase silence detection threshold",
                config_section="vad",
                config_key="min_silence_duration",
                current_value=current_min_silence,
                recommended_value=0.30,
                rationale=f"Current min_silence_duration ({current_min_silence}s) is too aggressive. "
                          f"Increasing to 0.30s gives the user more natural pause time.",
            ))

        if current_endpointing < 0.5:
            recs.append(Recommendation(
                severity="HIGH",
                issue_category="turn_taking",
                description="Agent interrupting user — increase endpointing delay",
                config_section="turn_detection",
                config_key="min_endpointing_delay",
                current_value=current_endpointing,
                recommended_value=0.5,
                rationale=f"Current min_endpointing_delay ({current_endpointing}s) causes premature endpointing. "
                          f"Increasing to 0.5s allows natural Hindi speech pauses.",
            ))

    if has_deadair_issues:
        # Long gaps — decrease thresholds  (but not if interruption issues exist)
        if not has_interruption_issues:
            if current_min_silence > 0.20:
                recs.append(Recommendation(
                    severity="MEDIUM",
                    issue_category="turn_taking",
                    description="Dead-air gaps detected — decrease silence threshold",
                    config_section="vad",
                    config_key="min_silence_duration",
                    current_value=current_min_silence,
                    recommended_value=max(0.10, current_min_silence - 0.10),
                    rationale="Long gaps between user speech and agent response. "
                              "Reducing silence threshold will speed up turn detection.",
                ))

    # VAD activation threshold
    current_activation = vad.get("activation_threshold", 0.5)
    if has_consecutive_user and current_activation > 0.5:
        recs.append(Recommendation(
            severity="MEDIUM",
            issue_category="turn_taking",
            description="Multiple consecutive user messages — VAD may be too sensitive",
            config_section="vad",
            config_key="activation_threshold",
            current_value=current_activation,
            recommended_value=0.5,
            rationale=f"VAD activation_threshold ({current_activation}) may be causing false "
                      f"end-of-speech detections. Lowering to 0.5 reduces false positives.",
        ))

    # ==============================
    # ROBOTIC SPEECH RECOMMENDATIONS
    # ==============================

    if robotic_score < 60:
        current_prompt = agent.get("prompt", "")

        # Append naturalness directive to prompt
        naturalness_addendum = (
            "\n\n      🎯 CRITICAL NATURALNESS RULES\n"
            "      • NEVER repeat the same sentence twice in a call.\n"
            "      • Vary your sentence structure and word choice.\n"
            "      • Keep responses to 1-2 SHORT sentences (under 20 words each).\n"
            "      • Use natural fillers: \"अच्छा\", \"जी\", \"ठीक है\", \"हाँ सर\".\n"
            "      • Sound warm and human, not like reading a script."
        )

        if "CRITICAL NATURALNESS RULES" not in current_prompt:
            recs.append(Recommendation(
                severity="HIGH",
                issue_category="robotic",
                description="Agent sounds robotic/repetitive — enhance prompt with naturalness directives",
                config_section="agent",
                config_key="prompt",
                current_value="[current prompt — too long to display]",
                recommended_value="[append naturalness directives]",
                rationale="Analysis shows repetitive phrases and overly long responses. "
                          "Adding explicit naturalness rules to the prompt improves human-likeness.",
            ))

    # Check for repeated phrases across calls
    if results.get("top_repeated_phrases"):
        top = results["top_repeated_phrases"]
        if len(top) > 2:
            recs.append(Recommendation(
                severity="MEDIUM",
                issue_category="robotic",
                description=f"{len(top)} phrases repeated across multiple calls — consider prompt tuning",
                config_section="agent",
                config_key="prompt",
                current_value="[current prompt]",
                recommended_value="[add variety instructions]",
                rationale="Same phrases appearing in many calls indicates the LLM is defaulting to "
                          "templated responses. Adding explicit variation instructions helps.",
            ))

    # ==============================
    # FLOW RECOMMENDATIONS
    # ==============================

    has_confusion = any(
        i.get("category") == "flow" and "confusion" in i.get("description", "").lower()
        for i in issues
    )

    if has_confusion or flow_score < 60:
        current_prompt = agent.get("prompt", "")
        clarity_addendum = (
            "\n\n      📋 CLARITY RULES\n"
            "      • If user seems confused, rephrase your question simply.\n"
            "      • Give examples when asking for ratings: \"जैसे 8, 9 या 10\"\n"
            "      • Never assume the user understood — confirm acknowledgment.\n"
            "      • If user asks \"क्या?\", repeat in simpler words."
        )

        if "CLARITY RULES" not in current_prompt:
            recs.append(Recommendation(
                severity="MEDIUM",
                issue_category="flow",
                description="User confusion detected — add clarity directives to prompt",
                config_section="agent",
                config_key="prompt",
                current_value="[current prompt]",
                recommended_value="[append clarity directives]",
                rationale="Users showed confusion patterns (asking 'क्या?', 'समझ नहीं आया'). "
                          "Adding clarity rules helps the agent explain things better.",
            ))

    return recs


# ==========================================
# APPLY CHANGES
# ==========================================

def apply_recommendations(cfg: dict, recs: list) -> dict:
    """Apply recommendations to config dict (in-memory). Returns modified config."""
    modified = dict(cfg)  # shallow copy

    prompt_additions = []

    for rec in recs:
        section = rec.config_section
        key = rec.config_key

        # Special handling for prompt modifications
        if section == "agent" and key == "prompt":
            if rec.issue_category == "robotic" and "naturalness" in rec.description.lower():
                naturalness_addendum = (
                    "\n\n      🎯 CRITICAL NATURALNESS RULES\n"
                    "      • NEVER repeat the same sentence twice in a call.\n"
                    "      • Vary your sentence structure and word choice.\n"
                    "      • Keep responses to 1-2 SHORT sentences (under 20 words each).\n"
                    "      • Use natural fillers: \"अच्छा\", \"जी\", \"ठीक है\", \"हाँ सर\".\n"
                    "      • Sound warm and human, not like reading a script."
                )
                prompt_additions.append(naturalness_addendum)

            elif rec.issue_category == "flow" and "clarity" in rec.description.lower():
                clarity_addendum = (
                    "\n\n      📋 CLARITY RULES\n"
                    "      • If user seems confused, rephrase your question simply.\n"
                    "      • Give examples when asking for ratings: \"जैसे 8, 9 या 10\"\n"
                    "      • Never assume the user understood — confirm acknowledgment.\n"
                    "      • If user asks \"क्या?\", repeat in simpler words."
                )
                prompt_additions.append(clarity_addendum)
            continue

        # Normal config key update
        if section not in modified:
            modified[section] = {}
        modified[section][key] = rec.recommended_value

    # Apply prompt additions
    if prompt_additions:
        current_prompt = modified.get("agent", {}).get("prompt", "")
        for addition in prompt_additions:
            if addition.strip()[:30] not in current_prompt:
                current_prompt += addition
        if "agent" not in modified:
            modified["agent"] = {}
        modified["agent"]["prompt"] = current_prompt

    return modified


def save_config(cfg: dict, backup: bool = True):
    """Save config to YAML, optionally creating a backup first."""
    if backup:
        backup_path = _CONFIG_PATH + ".bak"
        shutil.copy2(_CONFIG_PATH, backup_path)
        print(f"  💾 Backup saved: {backup_path}")

    with open(_CONFIG_PATH, "w", encoding="utf-8") as f:
        yaml.dump(cfg, f, allow_unicode=True, default_flow_style=False, sort_keys=False, width=120)

    print(f"  ✅ Config updated: {_CONFIG_PATH}")


# ==========================================
# CLI OUTPUT
# ==========================================

def severity_icon(sev: str) -> str:
    return {"HIGH": "🔴", "MEDIUM": "🟡", "LOW": "🔵"}.get(sev, "⚪")


def print_recommendations(recs: list):
    """Print recommendations to console."""
    print("\n" + "=" * 65)
    print("  🔧 VOICEBOT AUTOTUNER — Config Recommendations")
    print("=" * 65)

    if not recs:
        print("\n  ✅ No tuning changes recommended — current config looks good!\n")
        return

    print(f"\n  Found {len(recs)} recommendation(s):\n")

    # Group by category
    cats = {}
    for rec in recs:
        cats.setdefault(rec.issue_category, []).append(rec)

    cat_names = {
        "latency": "⏱  LATENCY",
        "turn_taking": "🔄 TURN-TAKING",
        "robotic": "🤖 ROBOTIC SPEECH",
        "flow": "📋 CONVERSATION FLOW",
    }

    for cat, rec_list in cats.items():
        print(f"  {cat_names.get(cat, cat.upper())}:")
        for rec in rec_list:
            print(f"    {severity_icon(rec.severity)} {rec.description}")
            if rec.config_key != "prompt":
                print(f"      Config: {rec.config_section}.{rec.config_key}")
                print(f"      Current:     {rec.current_value}")
                print(f"      Recommended: {rec.recommended_value}")
            print(f"      Rationale: {rec.rationale}")
            print()

    print("=" * 65)
    print("  ℹ️  Use --apply to apply these changes (creates backup first)")
    print("=" * 65 + "\n")


# ==========================================
# MAIN
# ==========================================

def main():
    parser = argparse.ArgumentParser(description="VoiceBot Autotuner — Config Tuning")
    parser.add_argument("--dry-run", action="store_true", default=True,
                        help="Show recommendations without applying (default)")
    parser.add_argument("--apply", action="store_true",
                        help="Apply recommended changes (creates config.yaml.bak)")
    args = parser.parse_args()

    cfg = load_config()
    results = load_results()

    print("\n🔧 Generating tuning recommendations...")
    recs = generate_recommendations(cfg, results)

    print_recommendations(recs)

    if args.apply and recs:
        print("\n🔧 Applying changes...")
        modified_cfg = apply_recommendations(cfg, recs)
        save_config(modified_cfg, backup=True)

        # Save applied changes log
        changes_log = {
            "timestamp": datetime.now().isoformat(),
            "changes": [
                {
                    "severity": r.severity,
                    "category": r.issue_category,
                    "section": r.config_section,
                    "key": r.config_key,
                    "old_value": str(r.current_value)[:100],
                    "new_value": str(r.recommended_value)[:100],
                    "rationale": r.rationale,
                }
                for r in recs
            ],
        }
        log_path = os.path.join(os.path.dirname(__file__), "autotuner_changes.json")
        with open(log_path, "w", encoding="utf-8") as f:
            json.dump(changes_log, f, ensure_ascii=False, indent=2)
        print(f"  📋 Changes log saved: {log_path}")


if __name__ == "__main__":
    main()
