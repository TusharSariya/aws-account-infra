"""Compute effective PodSet requests and place them within retained worker budgets."""

from decimal import Decimal

from .capacity import quantity, requests
from .effective import RESOURCES, eligible

MAX_PLACEMENT_STATES = 256


def podset_requests(podset):
    template = podset["template"]
    count = podset.get("minCount", podset.get("count", 1))
    declared = {
        resource
        for container in template["spec"].get("containers", [])
        + template["spec"].get("initContainers", [])
        for resource in container.get("resources", {}).get("requests", {})
    }
    declared.update(template["spec"].get("overhead", {}))
    return {
        resource: count * (1 if resource == "pods" else requests(template, resource))
        for resource in sorted(set(RESOURCES) | declared)
    }


def available_budget(profile, *, percent=100):
    return {
        resource: quantity(amount) * percent / 100
        for resource, amount in profile.items()
    }


def excess(demand, budget):
    return [
        (resource, amount, budget.get(resource, Decimal(0)))
        for resource, amount in demand.items()
        if amount > budget.get(resource, Decimal(0))
    ]


def placement(podsets, workers, free, *, allows=None):
    """Find one flavor per PodSet, charging all retained replicas to that flavor.

    A distinct PodSet can use a different worker. Stop searching a pathological
    grouping and leave it to Kueue. No speculative wake follows a search limit.
    """
    states = MAX_PLACEMENT_STATES
    candidates = []
    for podset in podsets:
        demand = podset_requests(podset)
        hosts = [
            host
            for host, node in workers.items()
            if (allows is None or allows(podset, host))
            and eligible(podset["template"]["spec"], node)
            and not excess(demand, free[host])
        ]
        if not hosts:
            return None
        candidates.append((hosts, demand))
    if not candidates or len(candidates) >= states:
        return None
    candidates.sort(key=lambda item: len(item[0]))

    def assign(index, remaining):
        nonlocal states
        if index == len(candidates):
            return remaining
        hosts, demand = candidates[index]
        for host in hosts:
            if not states:
                return None
            states -= 1
            budget = remaining[host]
            if excess(demand, budget):
                continue
            after = {
                resource: amount - demand.get(resource, Decimal(0))
                for resource, amount in budget.items()
            }
            solved = assign(index + 1, remaining | {host: after})
            if solved is not None:
                return solved
        return None

    return assign(0, free)
