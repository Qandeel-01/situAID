"""Unit tests for clustering.plan_incidents (pure logic, no database)."""
import os

os.environ.setdefault("DATABASE_URL", "postgresql://unused/unused")

from clustering import plan_incidents  # noqa: E402


def test_all_new_pixels_make_one_new_incident_per_cluster():
    comps, n_new = plan_incidents([(0, None), (1, None)])
    assert n_new == 2
    assert sorted(c["clusters"] == {0} or c["clusters"] == {1} for c in comps) == [True, True]


def test_new_pixels_join_existing_incident():
    comps, n_new = plan_incidents([(0, 7), (0, None)])
    assert n_new == 0
    assert comps == [{"clusters": {0}, "incidents": {7}, "has_new": True}]


def test_unchanged_cluster_needs_no_write():
    comps, n_new = plan_incidents([(0, 7)])
    assert comps == [] and n_new == 0


def test_two_incidents_in_one_cluster_merge():
    comps, _ = plan_incidents([(0, 3), (0, 9)])
    assert len(comps) == 1 and comps[0]["incidents"] == {3, 9}


def test_incident_split_across_clusters_stays_one_component():
    # Incident 5 has pixels in clusters 0 and 1 (link pixel aged out of the window);
    # cluster 1 also holds incident 2 and new pixels. Everything must resolve together.
    comps, n_new = plan_incidents([(0, 5), (1, 5), (1, 2), (1, None)])
    assert n_new == 0
    assert len(comps) == 1
    assert comps[0]["clusters"] == {0, 1} and comps[0]["incidents"] == {2, 5}
