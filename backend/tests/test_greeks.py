"""utils/greeks.py against textbook values and against the price it is the slope of."""
import pytest

from services.contract_replay import bs
from utils.greeks import _norm_cdf, compute_greeks, compute_greeks_extended


def test_normal_cdf_table_values():
    for x, p in ((-3, 0.0013499), (-1.96, 0.0249979), (-0.57, 0.2843388), (0, 0.5), (0.5, 0.6914625), (1, 0.8413447)):
        assert _norm_cdf(x) == pytest.approx(p, abs=1e-6)


@pytest.mark.parametrize("call", [True, False])
@pytest.mark.parametrize("k", [85.0, 95.0, 100.0, 105.0, 115.0])
def test_delta_and_theta_are_the_slopes_of_the_price(call, k):
    t, iv, side, day = 14 / 365, 0.5, "C" if call else "P", 1 / 365
    for g in (compute_greeks(100, k, t, 0.045, iv, call), compute_greeks_extended(100, k, t, 0.045, iv, call)):
        assert g["delta"] == pytest.approx((bs(100.01, k, t, iv, side) - bs(99.99, k, t, iv, side)) / 0.02, abs=1e-4)
        assert g["theta"] == pytest.approx((bs(100, k, t - day / 100, iv, side) - bs(100, k, t + day / 100, iv, side)) * 50, abs=1e-3)
