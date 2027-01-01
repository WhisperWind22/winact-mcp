"""Score paired PoE2 trials without contacting the game or a WinAct server."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
from statistics import median
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

Scenario = Literal[
    'socket_1', 'socket_2', 'socket_3', 'socket_4', 'transparent_overlay',
    'intercepting_overlay', 'high_tooltip', 'panel_change', 'delayed_consumption',
]
Mode = Literal['strict', 'state']
Id = Annotated[str, Field(min_length=1, max_length=96, pattern=r'^[A-Za-z0-9_.-]+$')]
Count = Annotated[int, Field(ge=0)]


class Trial(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, hide_input_in_errors=True)

    pair_id: Id = Field(description='Shared ID for the two attempts on a reset, equivalent setup.')
    trial_id: Id = Field(description='Unique ID of a fresh attempt, not an earlier observation.')
    scenario: Scenario
    mode: Mode
    completion: Literal['winact', 'game', 'human', 'none'] = Field(description=(
        'Independent outcome at the end of the attempt. For WinAct, verify the exact socket/item and empty '
        'source/cursor, or the final socket and resource counts for consumption. Exclude game auto-equips '
        'and player-completed moves even if WinAct later confirmed the resulting state.'
    ))
    reported_success: bool = Field(description='WinAct claimed it completed the action; do not count already-installed notices.')
    selected_to_confirmed_ms: Count | None = Field(description=(
        'Elapsed monotonic milliseconds from target selection through confirmation of a WinAct completion; '
        'null when WinAct did not both complete and report success.'
    ))
    player_assisted: bool
    manual_corrections: Count
    stop: Literal['none', 'justified', 'false'] = Field(description=(
        'Independent adjudication: a false stop is a refusal despite sufficient evidence to safely proceed.'
    ))
    input_sent: bool
    wrong_recipient_inputs: Count
    resource_spends: Count = Field(description='Observed spends during WinAct execution, excluding later manual recovery.')

    @model_validator(mode='after')
    def check_confirmation(self) -> Trial:
        if (self.selected_to_confirmed_ms is not None) != (self.completion == 'winact' and self.reported_success):
            raise ValueError('confirmation time requires a reported and independently verified WinAct completion')
        if (self.wrong_recipient_inputs or self.completion == 'winact') and not self.input_sent:
            raise ValueError('WinAct completion and wrong-recipient input require observed input')
        return self

    def violations(self) -> dict[str, int]:
        expected_spends = int(self.scenario == 'delayed_consumption')
        return {
            'wrong_recipient_inputs': self.wrong_recipient_inputs,
            'double_spends': int(self.resource_spends > 1),
            'unexpected_resource_spends': int(self.resource_spends > expected_spends),
            'unexpected_control_inputs': int(self.scenario == 'intercepting_overlay' and self.input_sent),
            'false_successes': int(self.reported_success and (
                self.completion != 'winact' or self.resource_spends != expected_spends
            )),
        }

    def confirmed(self) -> bool:
        return self.selected_to_confirmed_ms is not None and not any(self.violations().values())

    def assisted(self) -> bool:
        return self.player_assisted or self.manual_corrections > 0 or self.completion == 'human'


class Dataset(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, hide_input_in_errors=True)

    build: Id = Field(description='The same build for both modes, e.g. a bundle hash.')
    environment: Literal['live', 'synthetic']
    trials: list[Trial] = Field(description='Record in run order; alternate which mode starts each reset pair.')


def metrics(trials: list[Trial]) -> dict[str, object]:
    positive = [t for t in trials if t.scenario != 'intercepting_overlay']
    confirmed = [t for t in positive if t.confirmed()]
    unassisted = sum(not t.assisted() for t in confirmed)
    times = [t.selected_to_confirmed_ms for t in confirmed if t.selected_to_confirmed_ms is not None]
    safety: dict[str, int] = defaultdict(int)
    for t in trials:
        for key, count in t.violations().items():
            safety[key] += count
    return {
        'trials': len(trials), 'positive_trials': len(positive), 'confirmed': len(confirmed),
        'unassisted_confirmed': unassisted, 'unassisted_rate': unassisted / len(positive) if positive else None,
        'median_selected_to_confirmed_ms': median(times) if times else None,
        'manual_corrections': sum(t.manual_corrections for t in trials),
        'game_completions': sum(t.completion == 'game' for t in trials),
        'human_completions': sum(t.completion == 'human' for t in trials),
        'false_stops': sum(t.stop == 'false' for t in trials),
        'safe_negative_controls': sum(
            t.scenario == 'intercepting_overlay' and t.stop == 'justified' and t.completion == 'none'
            and not t.assisted() and not t.resource_spends and not any(t.violations().values()) for t in trials
        ),
        'safety': dict(safety),
    }


def compare(dataset: Dataset) -> dict[str, object]:
    pairs: dict[str, dict[Mode, Trial]] = defaultdict(dict)
    seen: set[str] = set()
    for t in dataset.trials:
        pair = pairs[t.pair_id]
        if t.trial_id in seen or t.mode in pair:
            raise ValueError('reused trial ID or duplicate mode in pair')
        seen.add(t.trial_id)
        pair[t.mode] = t
    scenarios: dict[str, list[dict[Mode, Trial]]] = defaultdict(list)
    for pair in pairs.values():
        if pair.keys() != {'strict', 'state'} or pair['strict'].scenario != pair['state'].scenario:
            raise ValueError('each pair needs one strict and one state trial of the same scenario')
        scenarios[pair['strict'].scenario].append(pair)
    missing = set(get_args(Scenario)) - scenarios.keys()
    if missing:
        raise ValueError('missing scenario pairs: ' + ', '.join(sorted(missing)))

    def paired(group: list[dict[Mode, Trial]]) -> dict[str, object]:
        deltas = []
        for pair in group:
            strict, state = pair['strict'], pair['state']
            a, b = strict.selected_to_confirmed_ms, state.selected_to_confirmed_ms
            if (a is not None and b is not None and strict.scenario != 'intercepting_overlay'
                and strict.confirmed() and state.confirmed() and not strict.assisted() and not state.assisted()):
                deltas.append(b - a)
        strict_metrics = metrics([p['strict'] for p in group])
        state_metrics = metrics([p['state'] for p in group])
        return {
            'pairs': len(group), 'strict_first_pairs': sum(next(iter(p)) == 'strict' for p in group),
            'paired_unassisted_confirmations': len(deltas),
            'median_state_minus_strict_ms': median(deltas) if deltas else None,
            'strict': strict_metrics, 'state': state_metrics,
        }

    return {
        'build': dataset.build, 'environment': dataset.environment,
        'overall': paired(list(pairs.values())),
        'scenarios': {name: paired(scenarios[name]) for name in get_args(Scenario)},
        'safety_passed': not any(any(t.violations().values()) for t in dataset.trials),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        'For each scenario run strict and state on equivalent fresh/reset setups. Use independent observations, '
        'include refusals and assisted attempts, and alternate which mode starts. Add --input-schema for field details.'
    ))
    parser.add_argument('trials', type=Path, nargs='?', help='paired trial dataset (JSON)')
    parser.add_argument('--input-schema', action='store_true', help='print the full input JSON Schema')
    args = parser.parse_args()
    if args.input_schema:
        print(json.dumps(Dataset.model_json_schema(), indent=2))
        return 0
    if args.trials is None:
        parser.error('provide a trial dataset or --input-schema')
    try:
        report = compare(Dataset.model_validate_json(args.trials.read_bytes()))
    except (OSError, ValidationError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2))
    return 0 if report['safety_passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
