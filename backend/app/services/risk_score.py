"""Transparent, explainable heuristic print success & risk score calculator (0-100).

Uses Bayesian weighted rating smoothing, print complexity factors, compatibility checks,
and PrintHub's own historical print run outcomes (manual cancels excluded from technical failures).
No external paid AI services are required.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Default risk adjustments per material type when DB override is not provided
DEFAULT_MATERIAL_RISK: dict[str, int] = {
    "PLA BASIC": 4,
    "PLA": 4,
    "PLA MATTE": 3,
    "PLA+": 3,
    "PLA SILK": -4,
    "PETG": -3,
    "PETG HF": -2,
    "PLA-CF": -6,
    "TPU": -12,
    "ABS": -15,
    "ASA": -14,
    "PA": -16,
    "PA-CF": -18,
    "PC": -18,
}

OPEN_FRAME_MODELS = {"a1", "a1_mini", "p1p"}
ENCLOSURE_MATERIALS = {"ABS", "ASA", "PA", "PA-CF", "PC"}


@dataclass
class RiskInput:
    # MakerWorld metadata (optional — missing data is NOT treated as bad!)
    model_rating: float | None = None          # 0.0 - 5.0
    model_rating_count: int | None = None
    profile_rating: float | None = None        # 0.0 - 5.0
    profile_rating_count: int | None = None
    successful_prints_reported: int | None = None
    downloads_count: int | None = None

    # Print properties
    duration_seconds: int | None = None
    weight_g: float | None = None
    plate_count: int = 1
    color_count: int = 1
    filament_changes: int | None = None
    material_type: str | None = None
    material_risk_override: int | None = None
    uses_supports: bool | None = None
    complexity_hint: str | None = None  # "low" | "medium" | "high"

    # Compatibility
    printer_model_code: str | None = None
    profile_compatible: bool | None = None
    filament_compatible: bool | None = None

    # Own historical data (non-manual-cancel runs only!)
    hist_model_success: int = 0
    hist_model_fail: int = 0
    hist_profile_success: int = 0
    hist_profile_fail: int = 0
    hist_printer_success: int = 0
    hist_printer_fail: int = 0
    hist_material_success: int = 0
    hist_material_fail: int = 0


@dataclass
class RiskResult:
    score: int
    level: str  # gering | mittel | erhoeht | hoch
    level_label: str
    color: str  # green | yellow | orange | red
    confidence: str  # gering | mittel | hoch
    confidence_label: str
    is_heuristic: bool
    disclaimer: str
    positive_factors: list[str] = field(default_factory=list)
    risk_factors: list[str] = field(default_factory=list)
    neutral_notes: list[str] = field(default_factory=list)
    breakdown: dict[str, Any] = field(default_factory=dict)


def bayesian_rating(rating: float, count: int, prior_mean: float = 4.2, prior_weight: int = 20) -> float:
    """Compute Bayesian weighted average rating so 5.0 with 2 reviews < 4.8 with 500 reviews."""
    r = max(0.0, min(5.0, float(rating)))
    n = max(0, int(count))
    return ((prior_weight * prior_mean) + (n * r)) / (prior_weight + n)


def calculate_risk_score(inp: RiskInput) -> RiskResult:
    base_score = 78.0
    score = base_score
    positive: list[str] = []
    risks: list[str] = []
    neutral: list[str] = []
    breakdown: dict[str, Any] = {"base": base_score}
    data_points = 0

    # 1. Bayesian MakerWorld ratings (model & profile)
    if inp.model_rating is not None and inp.model_rating_count is not None and inp.model_rating_count > 0:
        data_points += 2 if inp.model_rating_count >= 50 else 1
        bayes = bayesian_rating(inp.model_rating, inp.model_rating_count)
        adj = (bayes - 4.2) * 14.0  # approx -14 .. +11
        score += adj
        breakdown["model_rating_bayes"] = round(bayes, 2)
        breakdown["model_rating_adj"] = round(adj, 1)
        if inp.model_rating >= 4.5 and inp.model_rating_count >= 25:
            positive.append(f"{inp.model_rating:.1f} von 5 Sternen ({inp.model_rating_count} Bewertungen)")
        elif inp.model_rating_count < 10:
            neutral.append(f"Wenige Modellbewertungen vorhanden ({inp.model_rating_count})")
        elif inp.model_rating < 3.8:
            risks.append(f"Unterdurchschnittliche Modellbewertung ({inp.model_rating:.1f} Sterne)")
    else:
        neutral.append("Keine Modellbewertungen verfügbar (neutral gewertet)")

    if inp.profile_rating is not None and inp.profile_rating_count is not None and inp.profile_rating_count > 0:
        data_points += 2 if inp.profile_rating_count >= 20 else 1
        p_bayes = bayesian_rating(inp.profile_rating, inp.profile_rating_count, prior_mean=4.2, prior_weight=12)
        adj = (p_bayes - 4.2) * 10.0
        score += adj
        breakdown["profile_rating_bayes"] = round(p_bayes, 2)
        if inp.profile_rating >= 4.6 and inp.profile_rating_count >= 15:
            positive.append(f"Gut bewertetes Druckprofil ({inp.profile_rating:.1f} Sterne, {inp.profile_rating_count} Bewertungen)")
        elif inp.profile_rating < 3.8:
            risks.append(f"Durchwachsene Profilbewertung ({inp.profile_rating:.1f} Sterne)")

    if inp.successful_prints_reported is not None and inp.successful_prints_reported > 0:
        data_points += 1
        if inp.successful_prints_reported >= 100:
            score += 5
            positive.append(f"{inp.successful_prints_reported} gemeldete erfolgreiche Drucke")
        elif inp.successful_prints_reported >= 20:
            score += 3
            positive.append(f"{inp.successful_prints_reported} gemeldete erfolgreiche Drucke")

    if inp.downloads_count is not None and inp.downloads_count > 0:
        # Downloads only indicate data basis strength, NOT guaranteed print success!
        if inp.downloads_count >= 1000:
            data_points += 1
            neutral.append(f"Breite Datenbasis ({inp.downloads_count} Downloads)")

    # 2. Duration risk
    if inp.duration_seconds is not None and inp.duration_seconds > 0:
        data_points += 1
        hours = inp.duration_seconds / 3600.0
        if hours <= 2:
            score += 6
            positive.append(f"Kurze Druckdauer ({hours:.1f} Std.)")
        elif hours <= 6:
            score += 2
        elif hours <= 12:
            score -= 6
            risks.append(f"Längere Druckdauer ({hours:.1f} Std.)")
        elif hours <= 20:
            score -= 12
            risks.append(f"Sehr lange Druckdauer ({hours:.1f} Std.)")
        else:
            score -= 18
            risks.append(f"Extrem lange Druckdauer ({hours:.1f} Std.)")
        breakdown["duration_hours"] = round(hours, 2)

    # 3. Filament consumption & plate count
    if inp.weight_g is not None and inp.weight_g > 0:
        if inp.weight_g > 500:
            score -= 5
            risks.append(f"Hoher Materialverbrauch ({inp.weight_g:.0f} g)")
        elif inp.weight_g <= 60:
            score += 2

    if inp.plate_count > 1:
        penalty = min(10, (inp.plate_count - 1) * 3)
        score -= penalty
        risks.append(f"Mehrere Druckplatten ({inp.plate_count})")

    # 4. Multi-color & filament changes
    if inp.color_count > 1:
        penalty = min(14, (inp.color_count - 1) * 3.5)
        score -= penalty
        risks.append(f"{inp.color_count} verschiedene Farben im Druck")
    if inp.filament_changes is not None and inp.filament_changes > 0:
        if inp.filament_changes >= 200:
            score -= 9
            risks.append(f"Sehr viele Filamentwechsel ({inp.filament_changes})")
        elif inp.filament_changes >= 60:
            score -= 5
            risks.append(f"Viele Filamentwechsel ({inp.filament_changes})")

    # 5. Material type & enclosure compatibility
    if inp.material_type:
        mat_upper = inp.material_type.strip().upper()
        if inp.material_risk_override is not None:
            mat_adj = inp.material_risk_override
        else:
            mat_adj = DEFAULT_MATERIAL_RISK.get(mat_upper, 0)
            if mat_adj == 0:
                for key, val in DEFAULT_MATERIAL_RISK.items():
                    if key in mat_upper:
                        mat_adj = val
                        break
        score += mat_adj
        if mat_adj > 0:
            positive.append(f"Gutmütiges Material ({inp.material_type})")
        elif mat_adj <= -10:
            risks.append(f"Anspruchsvolles Material ({inp.material_type})")

        if (
            inp.printer_model_code
            and inp.printer_model_code.lower() in OPEN_FRAME_MODELS
            and any(em in mat_upper for em in ENCLOSURE_MATERIALS)
        ):
            score -= 18
            risks.append(f"{inp.material_type} benötigt einen geschlossenen Bauraum")

    # 6. Support structures & complexity
    if inp.uses_supports is True:
        score -= 5
        risks.append("Verwendet Supportstrukturen")
    elif inp.uses_supports is False:
        score += 3
        positive.append("Keine Supportstrukturen nötig")

    if inp.complexity_hint == "high":
        score -= 6
        risks.append("Hohe Modellkomplexität")
    elif inp.complexity_hint == "low":
        score += 3

    # 7. Profile & filament compatibility
    if inp.profile_compatible is True:
        score += 4
        positive.append("Passendes Druckprofil für vorhandenen Drucker")
    elif inp.profile_compatible is False:
        score -= 16
        risks.append("Druckprofil möglicherweise nicht direkt kompatibel")

    if inp.filament_compatible is False:
        score -= 15
        risks.append("Gewähltes Filament ist möglicherweise nicht kompatibel")

    # 8. Own historical data (Bayesian shrinkage — never overfits 1 print!)
    hist_sources = [
        ("Gleiches Modell", inp.hist_model_success, inp.hist_model_fail, 12.0, 2),
        ("Gleiches Druckprofil", inp.hist_profile_success, inp.hist_profile_fail, 10.0, 3),
        ("Druckermodell", inp.hist_printer_success, inp.hist_printer_fail, 8.0, 5),
        ("Material", inp.hist_material_success, inp.hist_material_fail, 8.0, 5),
    ]
    total_hist = 0
    for label, succ, fail, weight, prior_n in hist_sources:
        n = succ + fail
        if n <= 0:
            continue
        total_hist += n
        data_points += 2 if n >= 5 else 1
        # Smoothed rate relative to 0.85 baseline success rate
        smoothed = (succ + prior_n * 0.85) / (n + prior_n)
        adj = (smoothed - 0.85) * weight * 2.5
        score += adj
        rate_pct = int(round((succ / n) * 100))
        if rate_pct >= 85 and n >= 2:
            positive.append(f"Eigene Erfahrung ({label}): {rate_pct} % erfolgreich ({succ}/{n})")
        elif rate_pct < 65 and n >= 2:
            risks.append(f"Eigene Erfahrung ({label}): nur {rate_pct} % erfolgreich ({succ}/{n})")

    breakdown["historical_runs"] = total_hist
    final_score = int(round(max(0.0, min(100.0, score))))

    if final_score >= 85:
        level, label, color = "gering", "Geringes Risiko", "green"
    elif final_score >= 65:
        level, label, color = "mittel", "Mittleres Risiko", "yellow"
    elif final_score >= 40:
        level, label, color = "erhoeht", "Erhöhtes Risiko", "orange"
    else:
        level, label, color = "hoch", "Hohes Risiko", "red"

    if data_points >= 6 or total_hist >= 10:
        confidence, conf_label = "hoch", "Hohe Datengrundlage"
    elif data_points >= 3 or total_hist >= 3:
        confidence, conf_label = "mittel", "Mittlere Datengrundlage"
    else:
        confidence, conf_label = "gering", "Geringe Datengrundlage"

    is_heuristic = total_hist < 30
    disclaimer = (
        "Heuristischer Erfolgs-Score auf Basis verfügbarer Modell- und Eigendaten "
        "(noch nicht statistisch kalibriert)."
        if is_heuristic
        else "Erfolgs-Score unter Berücksichtigung einer breiten eigenen Druckhistorie."
    )

    return RiskResult(
        score=final_score,
        level=level,
        level_label=label,
        color=color,
        confidence=confidence,
        confidence_label=conf_label,
        is_heuristic=is_heuristic,
        disclaimer=disclaimer,
        positive_factors=positive,
        risk_factors=risks,
        neutral_notes=neutral,
        breakdown=breakdown,
    )
