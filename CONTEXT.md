# Minimal Polymarket bot

The words used in this new bot's purchase and sale history.

## Language

**Candidate**: A market outcome considered for purchase, with its question, selected option and a short reason.

**Outcome token**: The identifier for shares of a particular answer, such as Yes, No or one named option. It is not an order identifier.

**Buy fill**: Confirmed shares actually purchased at an actual price. Its record remains after those shares are sold.
_Avoid_: Open position as the name of a permanent purchase record.

**Sell fill**: Confirmed shares actually sold, linked to the purchase fill whose shares are being closed.
_Avoid_: Closed position as the name of a single partial sale.

**Holding**: Purchased shares minus sold shares for an outcome. It is calculated from fill history.

**Fully closed purchase**: A purchase whose confirmed linked sales account for all its purchased shares.

**Cash P&L**: Sale proceeds minus purchase spending during a period, without fees or the value of unsold shares.

**Weekly buying pause**: A pause in new purchases lasting to the end of the reporting week after the cash-loss limit is reached. Sale handling and recording still continue.

**Exit trigger**: A calculated price condition that causes the engine to attempt a sale.

**Price bound**: The maximum price permitted for a buy or minimum price permitted for a sell. It differs from the actual fill price and may differ from the exit trigger.
