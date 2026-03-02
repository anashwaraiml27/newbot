"""
VoiceBot Autotester — Automated Quality Analysis Engine
========================================================
Analyzes call transcripts and logs to detect conversation-quality issues:
  • Latency spikes & slow responses
  • Turn-taking problems (overlaps, dead-air, interruptions)
  • Robotic / repetitive agent phrases
  • Conversation flow issues (incomplete feedback, user confusion)
  • Combined naturalness score (0–100)

Usage:
  python autotester.py                        # Analyze all calls
  python autotester.py --file <path>          # Analyze single file
  python autotester.py --report               # Generate HTML report
  python autotester.py --report --file <path> # Report for single file
"""

import argparse
import glob
import json
import os
import sys
import yaml
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
from collections import Counter


# ==========================================
# CONFIG
# ==========================================

_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.yaml")


def load_config() -> dict:
    try:
        with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}


CFG = load_config()
_AT = CFG.get("autotester", {})

LATENCY_TARGET_MS       = _AT.get("latency_target_ms", 800)
LATENCY_CRITICAL_MS     = _AT.get("latency_critical_ms", 1200)
MIN_TURNS_VALID         = _AT.get("min_turns_for_valid_call", 3)
DEAD_AIR_THRESHOLD_MS   = _AT.get("dead_air_threshold_ms", 3000)
REPETITION_THRESHOLD    = _AT.get("repetition_threshold", 3)
W_LATENCY               = _AT.get("naturalness_weight_latency", 0.30)
W_TURNTAKING            = _AT.get("naturalness_weight_turntaking", 0.25)
W_ROBOTIC               = _AT.get("naturalness_weight_robotic", 0.20)
W_FLOW                  = _AT.get("naturalness_weight_flow", 0.25)


# ==========================================
# DATA CLASSES
# ==========================================

@dataclass
class Issue:
    category: str       # latency | turn_taking | robotic | flow
    severity: str       # HIGH | MEDIUM | LOW
    description: str
    turn_number: Optional[int] = None
    value: Optional[float] = None


@dataclass
class SubScore:
    name: str
    score: float        # 0-100
    issues: list = field(default_factory=list)
    details: dict = field(default_factory=dict)


@dataclass
class CallQualityReport:
    file_path: str
    phone_number: str = ""
    room_name: str = ""
    duration_seconds: int = 0
    total_turns: int = 0
    overall_score: float = 0.0
    latency_score: SubScore = None
    turntaking_score: SubScore = None
    robotic_score: SubScore = None
    flow_score: SubScore = None
    all_issues: list = field(default_factory=list)
    raw_latencies: list = field(default_factory=list)
    transcript: list = field(default_factory=list)


@dataclass
class AggregateReport:
    total_calls: int = 0
    avg_overall_score: float = 0.0
    avg_latency_ms: float = 0.0
    calls_above_target: int = 0
    systemic_issues: list = field(default_factory=list)
    per_call_reports: list = field(default_factory=list)
    top_repeated_phrases: list = field(default_factory=list)


# ==========================================
# FILE PARSING
# ==========================================

def parse_call_log(filepath: str) -> dict:
    """Parse a call_logs/*.json file (structured format with metadata)."""
    with open(filepath, "r", encoding="utf-8") as f:
        data = json.load(f)

    meta = data.get("call_metadata", {})
    transcript = data.get("transcript", [])

    return {
        "format": "call_log",
        "file": filepath,
        "phone_number": meta.get("phone_number", "unknown"),
        "room_name": meta.get("room_name", ""),
        "start_time": meta.get("start_time", ""),
        "end_time": meta.get("end_time", ""),
        "duration_seconds": meta.get("duration_seconds", 0),
        "total_turns": meta.get("total_turns", 0),
        "avg_latency_ms": meta.get("avg_response_latency_ms", 0),
        "latencies_ms": meta.get("latencies_ms", []),
        "transcript": transcript,
    }


def parse_transcript_file(filepath: str) -> dict:
    """Parse a transcript_*.json file (flat array of role/text/timestamp)."""
    with open(filepath, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, list):
        return None

    # Extract phone from filename: transcript_+917300993295.json
    basename = os.path.basename(filepath)
    phone = basename.replace("transcript_", "").replace(".json", "")

    # Calculate duration from timestamps
    duration = 0
    if len(data) >= 2:
        try:
            t_start = datetime.fromisoformat(data[0].get("timestamp", ""))
            t_end = datetime.fromisoformat(data[-1].get("timestamp", ""))
            duration = int((t_end - t_start).total_seconds())
        except (ValueError, TypeError):
            pass

    # Count turns (agent messages)
    total_turns = sum(1 for t in data if t.get("role") in ("assistant", "agent"))

    # Estimate latencies from timestamp gaps
    latencies = []
    for i in range(1, len(data)):
        prev = data[i - 1]
        curr = data[i]
        if prev.get("role") == "user" and curr.get("role") in ("assistant", "agent"):
            try:
                t1 = datetime.fromisoformat(prev["timestamp"])
                t2 = datetime.fromisoformat(curr["timestamp"])
                gap_ms = (t2 - t1).total_seconds() * 1000
                latencies.append(round(gap_ms))
            except (ValueError, TypeError, KeyError):
                pass

    avg_latency = sum(latencies) / len(latencies) if latencies else 0

    return {
        "format": "transcript",
        "file": filepath,
        "phone_number": phone,
        "room_name": "",
        "start_time": data[0].get("timestamp", "") if data else "",
        "end_time": data[-1].get("timestamp", "") if data else "",
        "duration_seconds": duration,
        "total_turns": total_turns,
        "avg_latency_ms": round(avg_latency),
        "latencies_ms": latencies,
        "transcript": data,
    }


def load_all_calls(base_dir: str) -> list:
    """Load all call data from call_logs/ and transcript_*.json files."""
    calls = []

    # 1. Call logs (structured)
    logs_dir = os.path.join(base_dir, "call_logs")
    if os.path.isdir(logs_dir):
        for fp in sorted(glob.glob(os.path.join(logs_dir, "*.json"))):
            try:
                calls.append(parse_call_log(fp))
            except Exception as e:
                print(f"  ⚠️ Skip {fp}: {e}")

    # 2. Root transcripts (flat)
    for fp in sorted(glob.glob(os.path.join(base_dir, "transcript_*.json"))):
        try:
            result = parse_transcript_file(fp)
            if result:
                calls.append(result)
        except Exception as e:
            print(f"  ⚠️ Skip {fp}: {e}")

    return calls


# ==========================================
# ANALYZER 1: LATENCY
# ==========================================

def analyze_latency(call_data: dict) -> SubScore:
    """Analyze response latency issues."""
    latencies = [l for l in call_data.get("latencies_ms", []) if l > 0]
    issues = []

    if not latencies:
        return SubScore(
            name="Latency",
            score=50.0,
            issues=[Issue("latency", "LOW", "No latency data available")],
            details={"avg_ms": 0, "max_ms": 0, "p95_ms": 0, "spikes": 0},
        )

    avg = sum(latencies) / len(latencies)
    max_lat = max(latencies)
    sorted_l = sorted(latencies)
    p95 = sorted_l[int(len(sorted_l) * 0.95)] if len(sorted_l) >= 2 else max_lat

    # Count spikes
    spike_count = sum(1 for l in latencies if l > LATENCY_CRITICAL_MS)
    over_target = sum(1 for l in latencies if l > LATENCY_TARGET_MS)

    # Scoring: 100 if avg <= 500ms, 0 if avg >= 2000ms
    if avg <= 500:
        score = 100.0
    elif avg <= LATENCY_TARGET_MS:
        score = 100.0 - ((avg - 500) / (LATENCY_TARGET_MS - 500)) * 30
    elif avg <= LATENCY_CRITICAL_MS:
        score = 70.0 - ((avg - LATENCY_TARGET_MS) / (LATENCY_CRITICAL_MS - LATENCY_TARGET_MS)) * 40
    else:
        score = max(0, 30.0 - ((avg - LATENCY_CRITICAL_MS) / 800) * 30)

    # Penalize spikes
    spike_penalty = spike_count * 5
    score = max(0, score - spike_penalty)

    # Issues
    if avg > LATENCY_CRITICAL_MS:
        issues.append(Issue("latency", "HIGH",
            f"Average latency {avg:.0f}ms critically exceeds {LATENCY_CRITICAL_MS}ms target",
            value=avg))
    elif avg > LATENCY_TARGET_MS:
        issues.append(Issue("latency", "MEDIUM",
            f"Average latency {avg:.0f}ms exceeds {LATENCY_TARGET_MS}ms target",
            value=avg))

    if spike_count > 0:
        issues.append(Issue("latency", "HIGH" if spike_count > 3 else "MEDIUM",
            f"{spike_count} latency spikes above {LATENCY_CRITICAL_MS}ms (max: {max_lat}ms)",
            value=max_lat))

    if p95 > LATENCY_CRITICAL_MS:
        issues.append(Issue("latency", "MEDIUM",
            f"P95 latency is {p95}ms — indicates inconsistent response time",
            value=p95))

    return SubScore(
        name="Latency",
        score=round(score, 1),
        issues=issues,
        details={
            "avg_ms": round(avg),
            "max_ms": max_lat,
            "p95_ms": p95,
            "spikes": spike_count,
            "over_target_count": over_target,
            "total_measured": len(latencies),
        },
    )


# ==========================================
# ANALYZER 2: TURN-TAKING
# ==========================================

def analyze_turn_taking(call_data: dict) -> SubScore:
    """Analyze turn-taking patterns for overlaps, dead-air, interruptions."""
    transcript = call_data.get("transcript", [])
    issues = []
    details = {
        "dead_air_gaps": 0,
        "rapid_turns": 0,
        "consecutive_agent": 0,
        "consecutive_user": 0,
    }

    if len(transcript) < 2:
        return SubScore(name="Turn-Taking", score=50.0, issues=[
            Issue("turn_taking", "LOW", "Insufficient transcript data")
        ], details=details)

    score = 100.0
    dead_air_count = 0
    rapid_count = 0
    consecutive_same_role = 0
    max_consecutive_user = 0
    max_consecutive_agent = 0

    # Analyze gaps and consecutives
    current_streak_role = None
    current_streak_count = 0

    for i in range(len(transcript)):
        entry = transcript[i]
        role = entry.get("role", "")

        # Track consecutive same-role
        if role == current_streak_role:
            current_streak_count += 1
        else:
            if current_streak_role == "user":
                max_consecutive_user = max(max_consecutive_user, current_streak_count)
            elif current_streak_role in ("agent", "assistant"):
                max_consecutive_agent = max(max_consecutive_agent, current_streak_count)
            current_streak_role = role
            current_streak_count = 1

        # Analyze timestamp gaps
        if i > 0:
            try:
                t1 = datetime.fromisoformat(transcript[i - 1].get("timestamp", ""))
                t2 = datetime.fromisoformat(entry.get("timestamp", ""))
                gap_ms = (t2 - t1).total_seconds() * 1000

                # Dead air: long gap between user finishing and agent responding
                prev_role = transcript[i - 1].get("role", "")
                if prev_role == "user" and role in ("agent", "assistant") and gap_ms > DEAD_AIR_THRESHOLD_MS:
                    dead_air_count += 1
                    issues.append(Issue("turn_taking", "HIGH",
                        f"Dead-air gap of {gap_ms:.0f}ms after user speech",
                        turn_number=i, value=gap_ms))

                # Rapid-fire: agent responding too fast (possible overlap)
                if prev_role == "user" and role in ("agent", "assistant") and gap_ms < 100:
                    rapid_count += 1

            except (ValueError, TypeError):
                pass

    # Track last streak
    if current_streak_role == "user":
        max_consecutive_user = max(max_consecutive_user, current_streak_count)
    elif current_streak_role in ("agent", "assistant"):
        max_consecutive_agent = max(max_consecutive_agent, current_streak_count)

    details["dead_air_gaps"] = dead_air_count
    details["rapid_turns"] = rapid_count
    details["consecutive_user"] = max_consecutive_user
    details["consecutive_agent"] = max_consecutive_agent

    # Multiple consecutive user messages = agent not responding
    if max_consecutive_user >= 3:
        issues.append(Issue("turn_taking", "HIGH",
            f"User spoke {max_consecutive_user} times consecutively without agent response — possible agent freeze",
            value=max_consecutive_user))
        score -= 20

    if max_consecutive_user == 2:
        issues.append(Issue("turn_taking", "MEDIUM",
            "User spoke twice without agent response — delayed processing",
            value=2))
        score -= 5

    # Multiple consecutive agent messages = bot rambling
    if max_consecutive_agent >= 3:
        issues.append(Issue("turn_taking", "MEDIUM",
            f"Agent sent {max_consecutive_agent} consecutive messages — possible rambling",
            value=max_consecutive_agent))
        score -= 10

    # Dead air penalty
    score -= dead_air_count * 15

    # Rapid-fire penalty
    if rapid_count > 2:
        issues.append(Issue("turn_taking", "MEDIUM",
            f"{rapid_count} rapid-fire responses (<100ms) — possible interruption",
            value=rapid_count))
        score -= rapid_count * 3

    return SubScore(
        name="Turn-Taking",
        score=round(max(0, min(100, score)), 1),
        issues=issues,
        details=details,
    )


# ==========================================
# ANALYZER 3: ROBOTIC SPEECH
# ==========================================

def analyze_robotic(call_data: dict, all_agent_phrases: list = None) -> SubScore:
    """Detect robotic / repetitive speech patterns."""
    transcript = call_data.get("transcript", [])
    issues = []
    score = 100.0

    agent_texts = []
    for entry in transcript:
        if entry.get("role") in ("agent", "assistant"):
            text = entry.get("text", "").strip()
            if text and text.lower() not in ("hello", ""):
                agent_texts.append(text)

    if not agent_texts:
        return SubScore(name="Robotic Speech", score=50.0, issues=[
            Issue("robotic", "LOW", "No agent text available for analysis")
        ], details={})

    # 1. Check for overly long responses (unnatural for phone calls)
    long_responses = 0
    for text in agent_texts:
        word_count = len(text.split())
        if word_count > 40:
            long_responses += 1

    if long_responses > 0:
        issues.append(Issue("robotic", "MEDIUM",
            f"{long_responses} overly long agent responses (>40 words) — unnatural for phone calls",
            value=long_responses))
        score -= long_responses * 8

    # 2. Check for exact repetitions within this call
    phrase_counts = Counter(agent_texts)
    repeated = {p: c for p, c in phrase_counts.items() if c >= 2}
    if repeated:
        for phrase, count in repeated.items():
            issues.append(Issue("robotic", "MEDIUM",
                f"Agent repeated exact phrase {count}x: \"{phrase[:60]}...\"" if len(phrase) > 60
                else f"Agent repeated exact phrase {count}x: \"{phrase}\"",
                value=count))
            score -= count * 5

    # 3. Check for scripted patterns (overly formal/template language)
    scripted_markers = [
        "as per our policy",
        "thank you for your valuable feedback",
        "is there anything else",
        "i understand your concern",
        "let me assure you",
    ]
    scripted_found = 0
    for text in agent_texts:
        text_lower = text.lower()
        for marker in scripted_markers:
            if marker in text_lower:
                scripted_found += 1
                issues.append(Issue("robotic", "LOW",
                    f"Scripted-sounding phrase detected: \"{marker}\""))
                break

    score -= scripted_found * 3

    # 4. Check response length variance (natural conversations have varied lengths)
    if len(agent_texts) >= 3:
        lengths = [len(t.split()) for t in agent_texts]
        avg_len = sum(lengths) / len(lengths)
        variance = sum((l - avg_len) ** 2 for l in lengths) / len(lengths)
        std_dev = variance ** 0.5

        if avg_len > 0 and std_dev / avg_len < 0.2:
            issues.append(Issue("robotic", "LOW",
                f"Very uniform response lengths (avg {avg_len:.0f} words, std {std_dev:.1f}) — sounds templated"))
            score -= 5

    # 5. Cross-call repetition check (if all_agent_phrases provided)
    cross_call_repeats = 0
    if all_agent_phrases:
        phrase_counter = Counter(all_agent_phrases)
        for text in agent_texts:
            if phrase_counter.get(text, 0) >= REPETITION_THRESHOLD:
                cross_call_repeats += 1

    if cross_call_repeats > 0:
        issues.append(Issue("robotic", "HIGH",
            f"{cross_call_repeats} phrases repeated across {REPETITION_THRESHOLD}+ calls — systematic scripting",
            value=cross_call_repeats))
        score -= cross_call_repeats * 8

    details = {
        "total_agent_messages": len(agent_texts),
        "long_responses": long_responses,
        "in_call_repeats": len(repeated),
        "cross_call_repeats": cross_call_repeats,
        "scripted_markers": scripted_found,
    }

    return SubScore(
        name="Robotic Speech",
        score=round(max(0, min(100, score)), 1),
        issues=issues,
        details=details,
    )


# ==========================================
# ANALYZER 4: CONVERSATION FLOW
# ==========================================

def analyze_flow(call_data: dict) -> SubScore:
    """Analyze conversation flow: completeness, confusion, premature endings."""
    transcript = call_data.get("transcript", [])
    issues = []
    score = 100.0

    total_turns = call_data.get("total_turns", 0)
    duration = call_data.get("duration_seconds", 0)

    if len(transcript) < MIN_TURNS_VALID:
        return SubScore(name="Conversation Flow", score=30.0, issues=[
            Issue("flow", "HIGH",
                f"Only {len(transcript)} messages — call too short for meaningful conversation",
                value=len(transcript))
        ], details={"total_messages": len(transcript)})

    # Collect all text for analysis
    agent_texts = []
    user_texts = []
    for entry in transcript:
        text = entry.get("text", "").strip()
        role = entry.get("role", "")
        if role in ("agent", "assistant"):
            agent_texts.append(text.lower())
        elif role == "user":
            user_texts.append(text.lower())

    all_agent_combined = " ".join(agent_texts)
    all_user_combined = " ".join(user_texts)

    # 1. Check if greeting was delivered
    greeting_delivered = False
    if transcript and transcript[0].get("role") in ("agent", "assistant"):
        first_text = transcript[0].get("text", "").lower()
        if any(w in first_text for w in ["नमस्ते", "namaste", "tvs", "feedback"]):
            greeting_delivered = True

    if not greeting_delivered:
        issues.append(Issue("flow", "LOW", "No proper greeting detected at call start"))
        score -= 5

    # 2. Check if rating was collected
    rating_collected = False
    rating_keywords = ["rating", "रेटिंग", "0 से 10", "number", "नंबर", "कितने"]
    for text in agent_texts:
        if any(k in text for k in rating_keywords):
            rating_collected = True
            break

    if not rating_collected:
        issues.append(Issue("flow", "MEDIUM",
            "No rating question detected — feedback collection may be incomplete"))
        score -= 10

    # 3. Check for user confusion signals
    confusion_markers = [
        "क्या बोल", "समझ नहीं", "samajh nahi", "nahi samjha",
        "क्या कह रहे", "kya bol", "repeat", "दोबारा", "फिर से",
        "क्या चीज़", "मतलब", "kya matlab",
    ]
    confusion_count = 0
    for text in user_texts:
        if any(m in text for m in confusion_markers):
            confusion_count += 1

    if confusion_count >= 3:
        issues.append(Issue("flow", "HIGH",
            f"User expressed confusion {confusion_count}x — agent explanations unclear",
            value=confusion_count))
        score -= 20
    elif confusion_count >= 1:
        issues.append(Issue("flow", "MEDIUM",
            f"User expressed confusion {confusion_count}x",
            value=confusion_count))
        score -= confusion_count * 5

    # 4. Check for proper closing
    proper_close = False
    closing_keywords = ["धन्यवाद", "thank", "good day", "have a", "शुक्रिया"]
    if agent_texts:
        last_agent = agent_texts[-1] if agent_texts else ""
        if any(k in last_agent for k in closing_keywords):
            proper_close = True

    if not proper_close:
        issues.append(Issue("flow", "MEDIUM",
            "No proper closing detected — call may have ended abruptly"))
        score -= 10

    # 5. Check for premature ending (very short calls with greeting + <2 turns)
    if duration > 0 and duration < 30 and len(transcript) < 5:
        issues.append(Issue("flow", "HIGH",
            f"Very short call ({duration}s, {len(transcript)} messages) — likely premature end",
            value=duration))
        score -= 20

    # 6. Check for "Hello" / disconnect patterns
    hello_count = sum(1 for t in agent_texts if t.strip().lower() in ["hello", "hello sir", "hello sir…"])
    if hello_count >= 2:
        issues.append(Issue("flow", "MEDIUM",
            f"Agent said 'Hello' {hello_count}x — possible connection/silence issues",
            value=hello_count))
        score -= hello_count * 5

    # 7. Check for agent responding in wrong language
    english_agent_count = 0
    for text in agent_texts:
        # Simple heuristic: if most chars are ASCII, it's English-heavy
        ascii_ratio = sum(1 for c in text if ord(c) < 128) / max(len(text), 1)
        if ascii_ratio > 0.8 and len(text) > 10:
            english_agent_count += 1

    if english_agent_count > 1:
        issues.append(Issue("flow", "MEDIUM",
            f"Agent used predominantly English in {english_agent_count} turns — should use Hindi/Hinglish",
            value=english_agent_count))
        score -= english_agent_count * 3

    details = {
        "total_messages": len(transcript),
        "greeting_delivered": greeting_delivered,
        "rating_collected": rating_collected,
        "confusion_count": confusion_count,
        "proper_close": proper_close,
        "hello_disconnects": hello_count,
    }

    return SubScore(
        name="Conversation Flow",
        score=round(max(0, min(100, score)), 1),
        issues=issues,
        details=details,
    )


# ==========================================
# COMBINED ANALYZER
# ==========================================

def analyze_call(call_data: dict, all_agent_phrases: list = None) -> CallQualityReport:
    """Run all analyzers on a single call and produce a quality report."""
    lat = analyze_latency(call_data)
    turn = analyze_turn_taking(call_data)
    rob = analyze_robotic(call_data, all_agent_phrases)
    flow = analyze_flow(call_data)

    # Weighted overall score
    overall = (
        lat.score * W_LATENCY +
        turn.score * W_TURNTAKING +
        rob.score * W_ROBOTIC +
        flow.score * W_FLOW
    )

    all_issues = lat.issues + turn.issues + rob.issues + flow.issues

    return CallQualityReport(
        file_path=call_data["file"],
        phone_number=call_data.get("phone_number", "unknown"),
        room_name=call_data.get("room_name", ""),
        duration_seconds=call_data.get("duration_seconds", 0),
        total_turns=call_data.get("total_turns", 0),
        overall_score=round(overall, 1),
        latency_score=lat,
        turntaking_score=turn,
        robotic_score=rob,
        flow_score=flow,
        all_issues=all_issues,
        raw_latencies=call_data.get("latencies_ms", []),
        transcript=call_data.get("transcript", []),
    )


def analyze_all(base_dir: str) -> AggregateReport:
    """Analyze all calls and produce an aggregate report."""
    print("\n🔍 Loading call data...")
    calls = load_all_calls(base_dir)
    print(f"   Found {len(calls)} call files\n")

    if not calls:
        print("❌ No call data found!")
        return AggregateReport()

    # Collect all agent phrases for cross-call analysis
    all_agent_phrases = []
    for call in calls:
        for entry in call.get("transcript", []):
            if entry.get("role") in ("agent", "assistant"):
                text = entry.get("text", "").strip()
                if text and text.lower() not in ("hello", ""):
                    all_agent_phrases.append(text)

    # Analyze each call
    reports = []
    for call in calls:
        report = analyze_call(call, all_agent_phrases)
        reports.append(report)

    # Aggregate stats
    scores = [r.overall_score for r in reports]
    avg_score = sum(scores) / len(scores) if scores else 0

    all_latencies = []
    for r in reports:
        all_latencies.extend([l for l in r.raw_latencies if l > 0])

    avg_lat = sum(all_latencies) / len(all_latencies) if all_latencies else 0
    calls_above = sum(1 for r in reports if r.latency_score and
                      r.latency_score.details.get("avg_ms", 0) > LATENCY_TARGET_MS)

    # Find systemic issues (appear in 50%+ of calls)
    issue_counter = Counter()
    for r in reports:
        seen_cats = set()
        for issue in r.all_issues:
            key = f"{issue.category}:{issue.description[:50]}"
            if key not in seen_cats:
                issue_counter[key] += 1
                seen_cats.add(key)

    threshold = len(reports) * 0.5
    systemic = []
    for key, count in issue_counter.most_common():
        if count >= threshold and count >= 2:
            systemic.append({
                "issue": key,
                "affected_calls": count,
                "percentage": round(count / len(reports) * 100),
            })

    # Top repeated phrases across calls
    phrase_counts = Counter(all_agent_phrases)
    top_repeated = [
        {"phrase": p[:80], "count": c}
        for p, c in phrase_counts.most_common(10)
        if c >= REPETITION_THRESHOLD
    ]

    return AggregateReport(
        total_calls=len(reports),
        avg_overall_score=round(avg_score, 1),
        avg_latency_ms=round(avg_lat),
        calls_above_target=calls_above,
        systemic_issues=systemic,
        per_call_reports=reports,
        top_repeated_phrases=top_repeated,
    )


# ==========================================
# CLI OUTPUT
# ==========================================

def severity_icon(sev: str) -> str:
    return {"HIGH": "🔴", "MEDIUM": "🟡", "LOW": "🔵"}.get(sev, "⚪")


def print_call_report(report: CallQualityReport, verbose: bool = False):
    """Print a single call report to console."""
    basename = os.path.basename(report.file_path)
    grade = "A" if report.overall_score >= 80 else "B" if report.overall_score >= 60 else "C" if report.overall_score >= 40 else "D"

    print(f"  📞 {basename}")
    print(f"     Phone: {report.phone_number}  |  Duration: {report.duration_seconds}s  |  Turns: {report.total_turns}")
    print(f"     Overall: {report.overall_score}/100 ({grade})")
    print(f"       ├─ Latency:      {report.latency_score.score}/100  (avg {report.latency_score.details.get('avg_ms', '?')}ms)")
    print(f"       ├─ Turn-Taking:  {report.turntaking_score.score}/100")
    print(f"       ├─ Robotic:      {report.robotic_score.score}/100")
    print(f"       └─ Flow:         {report.flow_score.score}/100")

    if report.all_issues:
        high = [i for i in report.all_issues if i.severity == "HIGH"]
        med = [i for i in report.all_issues if i.severity == "MEDIUM"]
        if high or med:
            print(f"     Issues:")
            for issue in high[:3]:
                print(f"       {severity_icon(issue.severity)} {issue.description}")
            for issue in med[:3]:
                print(f"       {severity_icon(issue.severity)} {issue.description}")
    print()


def print_aggregate_report(agg: AggregateReport):
    """Print aggregate analysis to console."""
    print("\n" + "=" * 65)
    print("  🧪 VOICEBOT AUTOTESTER — Quality Analysis Report")
    print("=" * 65)
    print(f"\n  📊 Calls Analyzed: {agg.total_calls}")
    print(f"  🎯 Avg Quality Score: {agg.avg_overall_score}/100")
    print(f"  ⏱  Avg Response Latency: {agg.avg_latency_ms}ms (target: {LATENCY_TARGET_MS}ms)")
    print(f"  ⚠️  Calls Above Target: {agg.calls_above_target}/{agg.total_calls}")
    print()

    # Systemic issues
    if agg.systemic_issues:
        print("  🔴 SYSTEMIC ISSUES (found in 50%+ of calls):")
        for si in agg.systemic_issues[:5]:
            print(f"     • {si['issue'].split(':', 1)[1]}")
            print(f"       Affected: {si['affected_calls']}/{agg.total_calls} calls ({si['percentage']}%)")
        print()

    # Repeated phrases
    if agg.top_repeated_phrases:
        print(f"  🤖 TOP REPEATED PHRASES (across {REPETITION_THRESHOLD}+ calls):")
        for rp in agg.top_repeated_phrases[:5]:
            print(f"     • ({rp['count']}x) \"{rp['phrase']}\"")
        print()

    # Per-call breakdown
    print("-" * 65)
    print("  PER-CALL BREAKDOWN:")
    print("-" * 65)

    # Sort by score (worst first)
    sorted_reports = sorted(agg.per_call_reports, key=lambda r: r.overall_score)
    for report in sorted_reports:
        print_call_report(report)

    print("=" * 65)
    print(f"  ✅ Analysis complete. Use --report to generate HTML report.")
    print("=" * 65 + "\n")


# ==========================================
# MAIN
# ==========================================

def main():
    parser = argparse.ArgumentParser(description="VoiceBot Autotester — Quality Analysis")
    parser.add_argument("--file", type=str, help="Analyze a single file")
    parser.add_argument("--report", action="store_true", help="Generate HTML report")
    parser.add_argument("--output", type=str, help="Custom output path for report")
    args = parser.parse_args()

    base_dir = os.path.dirname(os.path.abspath(__file__))

    if args.file:
        # Single file analysis
        filepath = args.file if os.path.isabs(args.file) else os.path.join(base_dir, args.file)
        if not os.path.exists(filepath):
            print(f"❌ File not found: {filepath}")
            sys.exit(1)

        print(f"\n🔍 Analyzing: {filepath}")
        if "call_logs" in filepath or "call_metadata" in open(filepath, "r", encoding="utf-8").read()[:100]:
            call_data = parse_call_log(filepath)
        else:
            call_data = parse_transcript_file(filepath)

        report = analyze_call(call_data)
        print()
        print_call_report(report, verbose=True)

        if args.report:
            from report_generator import generate_html_report
            agg = AggregateReport(
                total_calls=1,
                avg_overall_score=report.overall_score,
                avg_latency_ms=report.latency_score.details.get("avg_ms", 0),
                per_call_reports=[report],
            )
            output_path = args.output
            generate_html_report(agg, output_path)
    else:
        # Full analysis
        agg = analyze_all(base_dir)
        print_aggregate_report(agg)

        if args.report:
            from report_generator import generate_html_report
            output_path = args.output
            generate_html_report(agg, output_path)

    # Save results JSON for autotuner
    results_path = os.path.join(base_dir, "autotester_results.json")
    try:
        if args.file:
            results = {
                "timestamp": datetime.now().isoformat(),
                "single_file": True,
                "report": {
                    "file": report.file_path,
                    "overall_score": report.overall_score,
                    "latency": {"score": report.latency_score.score, "details": report.latency_score.details},
                    "turn_taking": {"score": report.turntaking_score.score, "details": report.turntaking_score.details},
                    "robotic": {"score": report.robotic_score.score, "details": report.robotic_score.details},
                    "flow": {"score": report.flow_score.score, "details": report.flow_score.details},
                    "issues": [{"category": i.category, "severity": i.severity, "description": i.description} for i in report.all_issues],
                },
            }
        else:
            results = {
                "timestamp": datetime.now().isoformat(),
                "single_file": False,
                "total_calls": agg.total_calls,
                "avg_overall_score": agg.avg_overall_score,
                "avg_latency_ms": agg.avg_latency_ms,
                "calls_above_target": agg.calls_above_target,
                "systemic_issues": agg.systemic_issues,
                "top_repeated_phrases": agg.top_repeated_phrases,
                "per_call": [
                    {
                        "file": r.file_path,
                        "overall_score": r.overall_score,
                        "latency_score": r.latency_score.score,
                        "latency_avg_ms": r.latency_score.details.get("avg_ms", 0),
                        "turntaking_score": r.turntaking_score.score,
                        "robotic_score": r.robotic_score.score,
                        "flow_score": r.flow_score.score,
                        "issue_count": len(r.all_issues),
                        "high_issues": sum(1 for i in r.all_issues if i.severity == "HIGH"),
                    }
                    for r in agg.per_call_reports
                ],
            }

        with open(results_path, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)
        print(f"💾 Results saved: {results_path}")

    except Exception as e:
        print(f"⚠️ Could not save results: {e}")


if __name__ == "__main__":
    main()
