import logging
import threading
import time

from cobald.interfaces import Pool, PoolDecorator
from cobald.daemon import service
from typing import Any

logger = logging.getLogger(__name__)


def _connect_to_db(backend: tuple[Any, ...]) -> Any:
    """Connect to SQL database of one of the supported types and return connection"""
    match backend:
        case ("sqlite", *connection_args):
            import sqlite3

            return sqlite3.connect(*connection_args)
        case ("postgresql", *connection_args):
            import psycopg2

            return psycopg2.connect(*connection_args)
        case _:
            raise NotImplementedError


def _parameter_marker(backend: tuple[Any, ...]) -> str:
    """Return the parameter marker used by the selected DB-API driver."""
    if backend[0] == "sqlite":
        return "?"
    if backend[0] == "postgresql":
        return "%s"
    raise NotImplementedError


def _scale_factor(
    load: float,
    threshold: float,
    actual_share: float,
    desired_share: float,
) -> float:
    """Return the fraction of the pool's utilisation to report.

    Above the threshold, pools using more than their desired share are
    throttled more, and pools using less are throttled less. At the resource
    limit, all pools report zero.
    """
    assert 0 <= threshold < 1
    assert threshold <= load <= 1

    if load == 1.0:
        return 0.0

    normalized_load = (load - threshold) / (1.0 - threshold)
    remaining = 1.0 - normalized_load
    share_ratio = actual_share / desired_share
    
    return remaining / (remaining + normalized_load * share_ratio)


@service(flavour=threading)
class SharedLimiter(PoolDecorator):
    """
    Limit on utilisation based on a resource shared between multiple pools

    :param target: the pool to which changes are applied
    :param backend: open tuple with backend database type name followed by the connection arguments, for example ``("sqlite", path)``
    :param pool_id: identifier unique among all pool instances, hosts and processes accessing the same ``resource_id`` in the same database
    :param resource_id: identifier shared by every pool that consumes the same resource in the database. Different resources must use different identifiers
    :param usage_weight: multiplier applied to ``target.supply`` to calculate consumption of the shared resource
    :param default_limit: resource limit to store if ``resource_id`` is not yet present in the database
    :param threshold: relative total resource load at or below which no throttling is applied
    :param shares: relative number of shares assigned to this pool. Its desired fraction is this value divided by the shares of all pools using the resource
    :param interval: seconds between updates of the shared resource state

    The weighted ``supply`` determines how much of the shared resource this pool
    is currently consuming, which is written to the database.

    Once the total consumption of all involved pools together exceeds
    ``threshold`` and is approaching the global maximum value defined in the
    database, the pool ``utilisation`` is gradually throttled in order to prevent
    further resource allocation.
    """

    @property
    def utilisation(self) -> float:
        return self.target.utilisation * self._utilisation_scale

    def run(self) -> None:
        """Periodically refresh the cached utilisation scale."""
        while True:
            self._update()
            time.sleep(self.interval)

    def _update(self) -> None:
        """Synchronize supply through the database and update the cached scale."""
        supply = float(self.target.supply)

        con = _connect_to_db(self.backend)
        parameter = _parameter_marker(self.backend)

        try:
            cur = con.cursor()

            cur.execute(
                f"UPDATE pool_supply SET supply = {parameter} "
                f"WHERE resource_id = {parameter} AND pool_id = {parameter}",
                (supply, self.resource_id, self.pool_id),
            )
            if cur.rowcount != 1:
                raise RuntimeError(
                    "pool is missing from the shared resource database: "
                    f"resource_id={self.resource_id!r}, pool_id={self.pool_id!r}"
                )

            con.commit()

            cur.execute(
                f"SELECT upper_limit FROM resources "
                f"WHERE resource_id = {parameter}",
                (self.resource_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise RuntimeError(
                    f"shared resource {self.resource_id!r} is missing from the database"
                )
            limit = float(row[0])

            if limit <= 0:
                raise RuntimeError(
                    "invalid resource limit read from database: "
                    f"resource_id={self.resource_id!r}, "
                    f"pool_id={self.pool_id!r}, "
                    f"backend={self.backend[0]!r}, "
                    f"row={row!r}, "
                    f"supply={supply!r}; "
                    "expected upper_limit to be greater than zero"
                )

            cur.execute(
                f"SELECT SUM(usage_weight * supply), SUM(shares) FROM pool_supply "
                f"WHERE resource_id = {parameter}",
                (self.resource_id,),
            )
            row = cur.fetchone()

            total_usage = float(row[0])
            total_shares = float(row[1])
            my_usage = self.usage_weight * supply
        finally:
            con.close()

        threshold = self.threshold

        # Throttle utilisation if the shared resource exceeds its threshold.
        load = min(total_usage / limit, 1.0)
        desired_share = self.shares / total_shares
        actual_share = None
        if load <= threshold:
            # A total usage of zero produces zero load and returns here, which
            # also prevents division by zero in the share calculation later.
            self._utilisation_scale = 1.0
        else:
            actual_share = my_usage / total_usage
            self._utilisation_scale = _scale_factor(
                load,
                threshold,
                actual_share,
                desired_share
            )

        logger.debug(
            "updated shared limit: resource=%r pool=%r supply=%s "
            "weighted_total=%s limit=%s load=%s shares=%s total_shares=%s "
            "desired_share=%s actual_share=%s scale=%s utilisation=%s",
            self.resource_id,
            self.pool_id,
            supply,
            total_usage,
            limit,
            load,
            self.shares,
            total_shares,
            desired_share,
            actual_share,
            self._utilisation_scale,
            self.utilisation,
        )

    def __init__(
        self,
        target: Pool,
        backend: tuple[Any, ...],
        pool_id: str,
        resource_id: str,
        usage_weight: float,
        default_limit: float,
        threshold: float = 0.9,
        shares: float = 1.0,
        interval: float = 1.0,
    ):
        super().__init__(target)

        assert 0 <= threshold < 1
        assert usage_weight > 0
        assert shares > 0
        assert default_limit > 0
        assert interval > 0

        self.backend = backend
        self.pool_id = pool_id
        self.resource_id = resource_id
        self.usage_weight = usage_weight
        self.default_limit = default_limit
        self.threshold = threshold
        self.shares = shares
        self.interval = interval
        self._utilisation_scale = 1.0

        self._prepare_db()
    
    def _prepare_db(self) -> None:
        """ 
        Prepare all the necessary tables in the DB.
        """

        con = _connect_to_db(self.backend)
        parameter = _parameter_marker(self.backend)

        try:
            cur = con.cursor()

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS resources (
                    resource_id TEXT PRIMARY KEY,
                    upper_limit REAL NOT NULL
                )
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS pool_supply (
                    resource_id TEXT NOT NULL,
                    pool_id TEXT NOT NULL,
                    usage_weight REAL NOT NULL,
                    shares REAL NOT NULL,
                    supply REAL NOT NULL,
                    PRIMARY KEY (resource_id, pool_id)
                )
                """
            )

            cur.execute(
                f"INSERT INTO resources(resource_id, upper_limit) "
                f"VALUES ({parameter}, {parameter}) "
                f"ON CONFLICT(resource_id) DO NOTHING",
                (self.resource_id, self.default_limit),
            )

            cur.execute(
                f"INSERT INTO pool_supply"
                f"(resource_id, pool_id, usage_weight, shares, supply) "
                f"VALUES ({parameter}, {parameter}, {parameter}, {parameter}, {parameter}) "
                f"ON CONFLICT(resource_id, pool_id) DO UPDATE SET "
                f"usage_weight = excluded.usage_weight, "
                f"shares = excluded.shares, supply = excluded.supply",
                (
                    self.resource_id,
                    self.pool_id,
                    self.usage_weight,
                    self.shares,
                    float(self.target.supply),
                ),
            )

            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()
