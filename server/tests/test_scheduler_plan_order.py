from types import SimpleNamespace
import unittest

from ortools.sat.python import cp_model

from app.services.scheduler_plan_order import add_same_project_plan_order_constraints


def _task(task_id, project_id, group_order, group_id, task_order=0):
    return SimpleNamespace(
        id=task_id,
        project_id=project_id,
        plan_order=task_order,
        top_level_task_id=group_id,
        top_level_plan_order=group_order,
    )


class SchedulerPlanOrderTests(unittest.TestCase):
    def _solve(self, tasks, task_dependencies=()):
        model = cp_model.CpModel()
        starts = {task.id: model.NewIntVar(0, 20, f"start_{task.id}") for task in tasks}
        ends = {task.id: model.NewIntVar(1, 21, f"end_{task.id}") for task in tasks}
        presences = {}
        for task in tasks:
            model.Add(ends[task.id] == starts[task.id] + 1)
            presences[(task.id, 4)] = model.NewBoolVar(f"uses_{task.id}_4")
            model.Add(presences[(task.id, 4)] == 1)
        model.Add(starts[tasks[0].id] == 10)
        model.Add(starts[tasks[1].id] == 0)
        add_same_project_plan_order_constraints(
            model,
            tasks=tasks,
            task_starts=starts,
            task_ends=ends,
            presences=presences,
            task_dependencies=task_dependencies,
        )
        solver = cp_model.CpSolver()
        return solver.StatusName(solver.Solve(model)), solver, starts

    def test_same_project_shared_instrument_follows_top_level_plan_order(self):
        tasks = [_task(1, 7, 1, 100), _task(2, 7, 2, 200)]

        status, _, _ = self._solve(tasks)

        self.assertEqual(status, "INFEASIBLE")

    def test_different_projects_can_keep_overlapping_schedule(self):
        tasks = [_task(1, 7, 1, 100), _task(2, 8, 2, 200)]

        status, solver, starts = self._solve(tasks)

        self.assertEqual(status, "OPTIMAL")
        self.assertEqual(solver.Value(starts[1]), 10)
        self.assertEqual(solver.Value(starts[2]), 0)

    def test_reverse_explicit_dependency_wins_over_plan_order(self):
        tasks = [_task(1, 7, 1, 100), _task(2, 7, 2, 200)]

        status, _, _ = self._solve(tasks, task_dependencies=[(1, 2)])

        self.assertEqual(status, "OPTIMAL")


if __name__ == "__main__":
    unittest.main()
