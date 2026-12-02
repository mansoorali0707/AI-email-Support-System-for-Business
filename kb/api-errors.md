# API errors and outages
categories: technical_issue

Check our status page first for any ongoing incident. During an incident the engineering team is already working on a fix and posts updates every 30 minutes.

A 500 Internal Server Error that is not linked to an incident usually means a problem processing a specific request. Send us the request ID from the response header X-Request-Id and the approximate time of the failed call, and we will trace it.

For 429 Too Many Requests, slow down and retry with exponential backoff.
