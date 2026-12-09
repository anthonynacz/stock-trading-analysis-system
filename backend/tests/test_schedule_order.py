"""The market-open jobs run in dependency order: phases do not wait for each other, only the clock separates them."""
import pytest

from services import scheduler as sched


def _minutes(job) -> int:
    fields = {f.name: str(f) for f in job.trigger.fields}
    return int(fields["hour"]) * 60 + int(fields["minute"])


@pytest.mark.asyncio
async def test_open_recommendations_run_30_minutes_after_the_open_and_after_their_inputs():
    sched.start_scheduler()
    try:
        at = {j.id: _minutes(j) for j in sched.scheduler.get_jobs()
              if j.id in ("open_options", "open_news", "open_recommendations", "midday_industries",
                          "postmarket_options", "postmarket_recommendations", "postmarket_industries")}
    finally:
        sched.shutdown_scheduler()
    assert at["open_recommendations"] == 10 * 60          # 09:30 open + 30 minutes
    assert at["open_options"] >= 9 * 60 + 35              # the regular session must be open
    # The inputs start at least 10 minutes before the recommendations, the industries 30+ minutes after.
    assert at["open_options"] + 10 <= at["open_recommendations"]
    assert at["open_news"] + 10 <= at["open_recommendations"]
    assert at["open_recommendations"] + 30 <= at["midday_industries"]
    assert at["postmarket_options"] + 10 <= at["postmarket_recommendations"]
    assert at["postmarket_recommendations"] + 30 <= at["postmarket_industries"]
