from math import sqrt

import psycopg
import pytest


def test_pgvector_ranks_by_euclidean_distance() -> None:
    with psycopg.connect(
        "host=db dbname=postgres user=postgres password=test connect_timeout=5"
    ) as db:
        db.execute("CREATE EXTENSION vector")
        db.execute("CREATE TEMP TABLE samples (id text, embedding vector(2))")
        db.execute("INSERT INTO samples VALUES ('A', '[1,0]'), ('B', '[0,1]')")

        for query, expected in [("[2,0]", ["A", "B"]), ("[0,2]", ["B", "A"])]:
            rows = db.execute(
                "SELECT id, embedding <-> %s::vector AS distance FROM samples ORDER BY distance",
                (query,),
            ).fetchall()
            assert [row[0] for row in rows] == expected
            assert [row[1] for row in rows] == pytest.approx([1, sqrt(5)])
