from typing import Mapping, Sequence, List, override

from datetime import date
from collections import defaultdict
from functools import cache

from optimization.call_problem import CallProblemBuilder
from optimization.solution import Solution, key_for_day
from optimization.constraint import Constraint, SerializableConstraint
from optimization.objective import combine_objectives, Objective, SerializableObjective
from dateutil import days_until_next_weekday, Weekday
from structs.project import Project
from structs.resident import Resident
from optimization.linear_problem import (
    PulpProblem,
    PulpSolutionResult,
    Variable,
    VariableLike,
)


class CallProblemBuilderImpl(CallProblemBuilder):
    def __init__(
        self,
        project: Project,
        debug_infeasibility: bool = False,
    ) -> None:
        self.start_date = project.start_date
        self.residents = {resident.name: resident for resident in project.availability}
        self.coverage = project.coverage

        self.problem = PulpProblem(
            "optimEYES",
            minimize=True,
            debug_infeasibility=debug_infeasibility,
            seed=project.seed,
            timeout=project.timeout,
        )

        self.num_days = len(next(iter(project.availability)).availability)
        self.num_residents = len(project.availability)

        # For each resident, create a variable representing every day
        self.day_vars = {resident.name: [] for resident in project.availability}
        for resident in project.availability:
            for day in range(len(resident.availability)):
                day_var = self.problem.new_binary_variable(
                    key_for_day(day, resident.name)
                )
                self.day_vars[resident.name].append(day_var)

        # Ensure even distribution within a year
        calls_per_resident_by_year = defaultdict(list)
        for resident in project.availability:
            calls_per_resident_by_year[resident.pgy].append(
                self.day_vars[resident.name]
            )
        self.mins_by_year = {}
        self.maxs_by_year = {}
        for year, calls_per_resident in calls_per_resident_by_year.items():
            upper = self.problem.max_of(
                calls_per_resident, self.num_days, f"max_calls_pgy{year}"
            )
            lower = self.problem.min_of(
                calls_per_resident, self.num_days, f"min_calls_pgy{year}"
            )
            self.maxs_by_year[year] = upper
            self.mins_by_year[year] = lower

        buddy_days = project.buddy_period or [False] * self.num_days
        assert (
            len(buddy_days) == self.num_days
        ), f"Invalid size of buddy list. Got {len(buddy_days)}, expected {self.num_days}"
        for day, is_buddy in enumerate(buddy_days):
            if is_buddy:
                # Ensure one PGY2 and one PGY3-5 is assigned to the day
                vars_by_pgy = self._vars_for_day_by_pgy(day)
                self.problem.add_constraint(sum(vars_by_pgy[2]) == 1)
                self.problem.add_constraint(
                    sum(vars_by_pgy[3] + vars_by_pgy[4] + vars_by_pgy.get(5, [])) == 1
                )
                remaining_vars = [
                    v
                    for pgy, vs in vars_by_pgy.items()
                    if pgy != 2 and pgy != 3 and pgy != 4 and pgy != 5
                    for v in vs
                ]
                if remaining_vars != []:
                    self.problem.add_constraint(sum(remaining_vars) == 0)
            else:
                all_residents_for_day = [
                    days_for_resident[day]
                    for days_for_resident in self.day_vars.values()
                ]
                self.problem.add_constraint(sum(all_residents_for_day) == 1)

        # Ensure a resident doesn't work two days in a row
        for days_for_resident in self.day_vars.values():
            for i in range(len(days_for_resident) - 1):
                self.problem.add_constraint(
                    days_for_resident[i] + days_for_resident[i + 1] <= 1
                )

        # Cache of q2s, q3s, etc
        self.qns: dict[int, dict[str, List[Variable]]] = {}
        self.va_vars: list[Variable] | None = None

    def _vars_for_day_by_pgy(self, day: int) -> Mapping[int, List[Variable]]:
        result = defaultdict(list)
        for name, days_for_resident in self.day_vars.items():
            result[self.residents[name].pgy].append(days_for_resident[day])
        return result

    @override
    def get_num_days(self) -> int:
        return self.num_days

    @override
    def get_start_date(self) -> date:
        return self.start_date

    @override
    def get_num_residents(self) -> int:
        return self.num_residents

    @override
    def get_residents(self) -> Mapping[str, Resident]:
        return self.residents

    @override
    def get_problem(self) -> PulpProblem:
        return self.problem

    @override
    def get_day_vars(self, pgys: set[int] | None = None) -> dict[str, list[Variable]]:
        if pgys is None:
            return self.day_vars
        else:
            return {
                name: vrs
                for name, vrs in self.day_vars.items()
                if self.residents[name].pgy in pgys
            }

    @override
    def get_vars_for_weekday(self, resident: str, weekday: Weekday) -> list[Variable]:
        day = days_until_next_weekday(self.start_date, weekday)
        day_vars = []
        while day < self.num_days:
            day_vars.append(self.day_vars[resident][day])
            day += 7
        return day_vars

    @override
    def get_vars_for_weekends(
        self, resident: str
    ) -> list[
        tuple[Variable, Variable] | tuple[None, Variable] | tuple[Variable, None]
    ]:
        result = []

        saturday = days_until_next_weekday(self.start_date, Weekday.SATURDAY)
        sunday = days_until_next_weekday(self.start_date, Weekday.SUNDAY)
        day_vars = self.day_vars[resident]
        if min(saturday, sunday) + 1 >= self.num_days:
            # No full weekends in call period
            return []
        elif sunday < saturday:
            # Call period starts on a Sunday
            result.append((None, day_vars[sunday]))
            sunday += 7

        while saturday < self.num_days:
            if sunday < self.num_days:
                result.append((day_vars[saturday], day_vars[sunday]))
            else:
                result.append((day_vars[saturday], None))
            saturday += 7
            sunday += 7

        return result

    @override
    def get_va_vars(self) -> list[Variable]:
        if self.va_vars is not None:
            return self.va_vars
        self.va_vars = []
        for name, days_for_resident in self.day_vars.items():
            for i, v in enumerate(days_for_resident):
                if self.residents[name].va[i]:
                    self.va_vars.append(v)
        return self.va_vars

    @override
    def get_qn_vars(self, n: int = 2) -> Mapping[str, Sequence[Variable]]:
        assert n >= 2, f"Invalid value for n: {n}"
        if n in self.qns:
            return self.qns[n]

        result = {}
        for resident, days_for_resident in self.day_vars.items():
            result[resident] = []
            for i in range(len(days_for_resident) - n):
                var = self.problem.new_binary_variable(f"q{n}_{resident}_{i}")
                var_slack = self.problem.new_continuous_variable(
                    f"q{n}_{resident}_{i}_cont", 0, 0.9
                )
                self.problem.add_constraint(
                    0.5 * days_for_resident[i] + 0.5 * days_for_resident[i + n]
                    == var + var_slack
                )
                result[resident].append(var)
        self.qns[n] = result
        return result

    @override
    def get_min_by_year(self, pgy: int) -> Variable:
        return self.mins_by_year[pgy]

    @override
    def get_max_by_year(self, pgy: int) -> Variable:
        return self.maxs_by_year[pgy]

    def _get_vars_by_years_on_weekdays(
        self, pgys: frozenset[int], weekdays: frozenset[Weekday]
    ) -> list[VariableLike]:
        residents = [r.name for r in self.residents.values() if r.pgy in pgys]
        resident_vars: dict[str, list[Variable]] = {}
        for resident in residents:
            rvs: list[Variable] = []
            for weekday in weekdays:
                rvs.extend(self.get_vars_for_weekday(resident, weekday))
            resident_vars[resident] = rvs

        return [sum(rvs) for rvs in resident_vars.values()]

    @staticmethod
    def _weekdays_key(weekdays: frozenset[Weekday]) -> str:
        return "+".join([w.human_name()[:3] for w in sorted(list(weekdays))])

    @override
    @cache
    def get_min_by_years_on_weekdays(
        self, pgys: frozenset[int], weekdays: frozenset[Weekday]
    ) -> Variable:
        rvs = self._get_vars_by_years_on_weekdays(pgys, weekdays)
        pgys_str = "+".join([str(pgy) for pgy in sorted(list(pgys))])
        weekdays_str = CallProblemBuilderImpl._weekdays_key(weekdays)
        return self.problem.min_of(
            rvs, self.num_days, f"min_calls_pgys{pgys_str}_on_{weekdays_str}"
        )

    @override
    @cache
    def get_max_by_years_on_weekdays(
        self, pgys: frozenset[int], weekdays: frozenset[Weekday]
    ) -> Variable:
        rvs = self._get_vars_by_years_on_weekdays(pgys, weekdays)
        pgys_str = "+".join([str(pgy) for pgy in sorted(list(pgys))])
        weekdays_str = CallProblemBuilderImpl._weekdays_key(weekdays)
        return self.problem.max_of(
            rvs, self.num_days, f"max_calls_pgys{pgys_str}_on_{weekdays_str}"
        )

    def apply_constraints(
        self, constraints: list[Constraint] | list[SerializableConstraint]
    ) -> None:
        for constraint_builder in constraints:
            if not constraint_builder.enabled:
                continue
            for constraint in constraint_builder.get_constraints(self):
                self.problem.add_constraint(constraint)

    def set_objectives(
        self, objective_hierarchy: list[Objective] | list[SerializableObjective]
    ) -> None:
        objective = combine_objectives(self, objective_hierarchy)
        self.problem.set_objective(objective)

    def solve(self) -> Solution | PulpSolutionResult:
        solution = self.problem.solve()
        outcome = solution.outcome()
        if outcome != PulpSolutionResult.SUCCESS:
            return outcome

        return Solution(
            solution.get_objective_value(),
            solution.get_variables(),
            self.start_date,
            self.num_days,
            self.residents,
            self.coverage,
        )
