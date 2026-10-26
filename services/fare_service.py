"""Reusable fare calculation service.

RideAssist prototype parameters only.
These values do NOT represent the actual pricing of the providers.

Formula
-------
Base Estimated Fare =
    Base Fare + (Distance x Per-Km Rate) + (Duration x Per-Minute Rate)
    + Booking Fee + Toll

Final Estimated Fare = Base Estimated Fare x Demand Ratio
    (rounded to the nearest rupee)
"""

from provider_rates import PROVIDER_RATES
from demand_config import DEMAND_RATIO


def calculate_fare(provider, vehicle_type, distance_km, duration_min, toll=0):
    """Calculate fare for a given provider and vehicle type.

    Parameters
    ----------
    provider : str
        "Uber", "Ola", or "Rapido"
    vehicle_type : str
        "Bike", "Auto", or "Cab"
    distance_km : float
        Trip distance in kilometres (must be > 0).
    duration_min : float
        Trip estimated duration in minutes (must be > 0).
    toll : float, optional
        Any toll charges in INR (default 0).

    Returns
    -------
    dict with keys: provider, vehicleType, distanceKm, durationMin, toll,
         baseEstimatedFare, demandRatio, demandIncreasePercent, estimatedFare
    """
    if distance_km <= 0:
        raise ValueError("Distance must be greater than 0")

    if duration_min <= 0:
        raise ValueError("Duration must be greater than 0")

    provider_config = PROVIDER_RATES.get(provider)
    if not provider_config:
        raise ValueError("Unknown provider")

    vehicle_config = provider_config.get(vehicle_type)
    if not vehicle_config:
        raise ValueError(f"{vehicle_type} is not available for {provider}")

    provider_demand = DEMAND_RATIO.get(provider)
    if not provider_demand:
        raise ValueError("Invalid demand ratio for provider")
    demand_ratio = provider_demand.get(vehicle_type)
    if not demand_ratio or demand_ratio <= 0:
        raise ValueError(f"Invalid demand ratio for {vehicle_type} on {provider}")

    base_estimated_fare = (
        vehicle_config["baseFare"]
        + (distance_km * vehicle_config["perKm"])
        + (duration_min * vehicle_config["perMin"])
        + vehicle_config["bookingFee"]
        + toll
    )

    final_estimated_fare = base_estimated_fare * demand_ratio

    demand_increase_percent = (demand_ratio - 1) * 100

    return {
        "provider": provider,
        "vehicleType": vehicle_type,
        "distanceKm": distance_km,
        "durationMin": duration_min,
        "toll": toll,
        "baseEstimatedFare": round(base_estimated_fare, 2),
        "demandRatio": demand_ratio,
        "demandIncreasePercent": round(demand_increase_percent, 2),
        "estimatedFare": round(final_estimated_fare),
    }
