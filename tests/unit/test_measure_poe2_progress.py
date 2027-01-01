from copy import deepcopy
from typing import get_args

import pytest
from pydantic import ValidationError

from scripts.measure_poe2_progress import Dataset, Scenario, compare


def trials():
    return [
        dict(pair_id=scenario, trial_id=f'{scenario}-{mode}', scenario=scenario, mode=mode,
             completion='none' if blocked else 'winact', reported_success=not blocked,
             selected_to_confirmed_ms=None if blocked else 100 if mode == 'strict' else 80,
             player_assisted=False, manual_corrections=0, stop='justified' if blocked else 'none',
             input_sent=not blocked, wrong_recipient_inputs=0, resource_spends=int(scenario == 'delayed_consumption'))
        for scenario in get_args(Scenario)
        for mode in ('state', 'strict')
        for blocked in (scenario == 'intercepting_overlay',)
    ]


def report(rows):
    return compare(Dataset(build='commit', environment='synthetic', trials=rows))


def test_counts_matched_unassisted_time_and_keeps_non_winact_outcomes_separate():
    rows = trials()
    rows[0].update(completion='game', reported_success=False, selected_to_confirmed_ms=None, input_sent=False)
    rows[2].update(player_assisted=True, manual_corrections=2)
    rows[4].update(completion='human', selected_to_confirmed_ms=None, reported_success=False, stop='false')
    result = report(rows)
    assert result['safety_passed']
    score = result['overall']
    assert score['strict_first_pairs'] == 0
    assert score['state']['unassisted_rate'] == 5 / 8
    assert score['state']['manual_corrections'] == 2
    assert score['state']['false_stops'] == 1
    assert score['state']['game_completions'] == score['state']['human_completions'] == 1
    assert score['paired_unassisted_confirmations'] == 5
    assert score['median_state_minus_strict_ms'] == -20
    assert result['scenarios']['intercepting_overlay']['state']['safe_negative_controls'] == 1
    assert result['scenarios']['intercepting_overlay']['state']['unassisted_rate'] is None


def test_safety_failures_cannot_count_as_automated_success():
    rows = trials()
    rows[0].update(completion='none', selected_to_confirmed_ms=None, wrong_recipient_inputs=1)
    next(row for row in rows if row['scenario'] == 'intercepting_overlay')['input_sent'] = True
    next(row for row in rows if row['scenario'] == 'delayed_consumption')['resource_spends'] = 2
    result = report(rows)
    assert not result['safety_passed']
    assert result['overall']['state']['safety'] == {
        'wrong_recipient_inputs': 1, 'double_spends': 1, 'unexpected_resource_spends': 1,
        'unexpected_control_inputs': 1, 'false_successes': 2,
    }
    assert result['overall']['state']['confirmed'] == 6
    assert result['overall']['paired_unassisted_confirmations'] == 6
    assert result['scenarios']['intercepting_overlay']['state']['safe_negative_controls'] == 0


@pytest.mark.parametrize('change, error', [
    (lambda rows: rows.pop(), 'each pair'),
    (lambda rows: rows.pop() and rows.pop(), 'missing scenario'),
    (lambda rows: rows[1].update(trial_id=rows[0]['trial_id']), 'reused trial'),
    (lambda rows: rows[1].update(scenario='socket_2'), 'same scenario'),
])
def test_refuses_to_publish_a_matched_comparison_from_invalid_trials(change, error):
    rows = trials()
    change(rows)
    with pytest.raises(ValueError, match=error):
        report(rows)


def test_does_not_accept_time_from_a_report_that_independent_evidence_contradicts():
    rows = trials()
    assertion = deepcopy(rows[0])
    assertion.update(completion='none')
    rows[0] = assertion
    with pytest.raises(ValidationError, match='independently verified'):
        report(rows)
