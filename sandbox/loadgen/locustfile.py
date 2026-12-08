"""Steady shop traffic: browse, view cart and check out.

20 users at 1 request/s each gives ~20 req/s, of which ~6/s are checkouts.
Web UI: http://localhost:8089
"""

import random

from locust import HttpUser, constant_throughput, task


class Shopper(HttpUser):
    wait_time = constant_throughput(1)

    def on_start(self) -> None:
        self.headers = {"Authorization": f"Bearer user-{random.randint(1, 500)}"}  # noqa: S311

    @task(5)
    def browse(self) -> None:
        self.client.get("/products", name="/products")

    @task(2)
    def view_cart(self) -> None:
        self.client.get("/cart", headers=self.headers, name="/cart")

    @task(3)
    def checkout(self) -> None:
        self.client.post("/checkout", headers=self.headers, name="/checkout")
