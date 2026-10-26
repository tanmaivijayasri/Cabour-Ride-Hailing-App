# Demand ratio configuration — manually editable.
#
# RideAssist prototype parameters only.
# These values do NOT represent the actual surge percentages of the providers.
#
# Meaning:
#   1.00 → no demand adjustment
#   1.15 → +15% RideAssist prototype adjustment
#   1.30 → +30% RideAssist prototype adjustment
#
# Structure: Provider → Vehicle Type → Ratio
# Each vehicle type has its own independent demand value per provider.

DEMAND_RATIO = {
    "Uber": {
        "Bike": 1.10,   # +10% surge on Uber Bike
        "Auto": 1.25,   # +25% surge on Uber Auto
        "Cab":  1.40,   # +40% surge on Uber Cab
    },
    "Ola": {
        "Bike": 0.90,   # -10% (Ola Bike cheaper, low demand)
        "Auto": 1.15,   # +15% surge on Ola Auto
        "Cab":  1.30,   # +30% surge on Ola Cab
    },
    "Rapido": {
        "Bike": 1.20,   # +20% surge on Rapido Bike
        "Auto": 1.05,   # +5% surge on Rapido Auto
        "Cab":  1.00,   # no surge on Rapido Cab
    },
}
