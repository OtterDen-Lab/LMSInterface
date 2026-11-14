import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "summarize_feedback",
    Path(__file__).resolve().parents[2] / "scripts" / "summarize_feedback.py",
)
analysis = importlib.util.module_from_spec(spec)
spec.loader.exec_module(analysis)


def epoch(epoch, loss, accuracy, seconds):
    return dict(
        epoch=epoch, train_loss=loss, validation_loss=loss,
        train_accuracy=accuracy, validation_accuracy=accuracy,
        epoch_seconds=seconds,
    )


def test_epoch_summary_preserves_regressions_and_population_stddev():
    result = analysis.summarize_epochs([
        epoch(1, 5, .1, 2), epoch(2, 2, .5, 4), epoch(3, 3, .3, 6),
    ])
    assert result["max_epoch_improvement_train_loss"] == 3
    assert result["avg_epoch_improvement_train_loss"] == 1
    assert result["best_train_loss_epoch"] == 2
    assert result["max_epoch_improvement_validation_accuracy"] == pytest.approx(.4)
    assert result["avg_epoch_improvement_validation_accuracy"] == pytest.approx(.1)
    assert result["epoch_seconds_stddev"] == pytest.approx((8 / 3) ** .5)


def test_single_epoch_has_no_improvement():
    result = analysis.summarize_epochs([epoch(1, 2, .5, 3)])
    assert result["avg_epoch_improvement_train_loss"] == ""
    assert result["epoch_seconds_stddev"] == 0


def test_missing_epoch_is_not_treated_as_single_epoch_improvement():
    with pytest.raises(ValueError, match="consecutive"):
        analysis.summarize_epochs([epoch(1, 2, .5, 3), epoch(3, 1, .6, 4)])
