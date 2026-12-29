"""Shared official difficulty faces and reviewed rating changes."""

from dataclasses import dataclass


@dataclass(frozen=True)
class RatingCorrection:
    name: str
    mode: str
    stars: int
    face: int
    former_demon: str
    reviewed: str


# Boomlings fields 8/9/18/43 and Strange Ratings, reviewed by level ID.
CORRECTIONS = {
    71681909: RatingCorrection("Luster", "classic", 9, 2, "Easy", "2026-12-29"),
    74593535: RatingCorrection("Smetana", "classic", 9, 3, "Medium", "2026-12-29"),
}

FACE_NAMES = ("Unrated", "auto", "easy", "normal", "hard", "hard", "harder", "harder", "insane", "insane")


def face_index(level) -> int:
    """Return a diffIcon index. Field 43 can survive a downgrade."""
    if getattr(level, "is_demon", False):
        code = getattr(level, "demon_difficulty", None)
        return {0: 13, 3: 11, 4: 12, 5: 14, 6: 15}.get(code, 10) if type(code) is int else 10
    if getattr(level, "is_auto", False):
        return 1
    numerator = getattr(level, "difficulty_numerator", None)
    denominator = getattr(level, "difficulty_denominator", None)
    if type(numerator) is int and type(denominator) is int and denominator > 0:
        tier, remainder = divmod(numerator, denominator)
        if not remainder and 1 <= tier <= 5:
            return (2, 3, 4, 6, 8)[tier - 1]
    stars = getattr(level, "stars", None)
    if type(stars) is int and 0 <= stars < 10:
        return stars
    return 10 if stars == 10 else 0
