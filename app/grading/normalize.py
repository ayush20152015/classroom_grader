def normalized_score(score: float, min_marks: float, max_marks: float) -> float:
    """Min-max normalisation to 0..1: (score - min) / (max - min), score clamped first."""
    if max_marks <= min_marks:
        raise ValueError("max_marks must be greater than min_marks")
    clamped = min(max(score, min_marks), max_marks)
    return (clamped - min_marks) / (max_marks - min_marks)
