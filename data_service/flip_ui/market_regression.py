"""Chronologically validated county and subtype regressions for sparse markets."""
from collections import Counter
from datetime import date
from math import log1p


class RegionalRegression:
    def __init__(self, rows, as_of, subtype):
        import numpy as np

        self.np = np
        self.as_of = as_of
        self.detached = subtype == 'detached'
        self.rows = [row for row in rows if row.get('coordinates')]
        self.ready = False
        earlier = [row for row in self.rows if (as_of - date.fromisoformat(row['sale_date'])).days > 90]
        recent = [row for row in self.rows if (as_of - date.fromisoformat(row['sale_date'])).days <= 90]
        if len(earlier) < 100 or len(recent) < 20:
            return
        self._fit(earlier)
        prices = np.asarray([row['price'] for row in recent], dtype=float)
        predictions = np.exp(self._predict(recent))
        residuals = np.log(prices / predictions)
        absolute = np.abs(predictions / prices - 1)
        self.median_error = float(np.median(absolute))
        self.large_error_fraction = float(np.mean(absolute > .30))
        if self.median_error > .22 or self.large_error_fraction > .30:
            return
        self.error_range = tuple(float(q) for q in np.quantile(residuals, (.10, .90)))
        self.validation_count = len(recent)
        self.ready = True
        self._fit(self.rows)

    def _values(self, row):
        lat, lon = row['coordinates']
        return [lat, lon, (lat - 37.5)**2, (lon + 122)**2, log1p(row['sqft']),
                log1p(row.get('lot') or 0) if self.detached else 0,
                row.get('beds') or self.typical['beds'], row.get('baths') or self.typical['baths'],
                row.get('year') or self.typical['year'],
                (date.fromisoformat(row['sale_date']) - self.as_of).days / 365 if row.get('sale_date') else 0]

    def _matrix(self, rows):
        np = self.np
        vectors = (np.asarray([self._values(row) for row in rows]) - self.center) / self.spread
        vectors = np.column_stack((np.ones(len(rows)), vectors, np.zeros((len(rows), len(self.offsets)))))
        for i, row in enumerate(rows):
            for field in ('city', 'zip'):
                if (key := (field, row.get(field))) in self.offsets:
                    vectors[i, 11 + self.offsets[key]] = 1
        return vectors

    def _fit(self, rows):
        np = self.np
        self.typical = {key: float(np.median([row[key] for row in rows if row.get(key)] or [fallback]))
                        for key, fallback in (('beds', 3), ('baths', 2), ('year', 1975))}
        raw = np.asarray([self._values(row) for row in rows])
        self.center = raw.mean(axis=0)
        self.spread = np.maximum(raw.std(axis=0), 1e-8)
        groups = Counter((field, row[field]) for field in ('city', 'zip') for row in rows if row.get(field))
        self.offsets = {key: index for index, key in enumerate(key for key, n in groups.items() if n >= 12)}
        vectors = self._matrix(rows)
        penalties = np.eye(vectors.shape[1]) * 12
        penalties[0, 0] = 0
        self.coefficients = np.linalg.solve(vectors.T @ vectors + penalties,
                                           vectors.T @ np.log([row['price'] for row in rows]))

    def _predict(self, rows):
        return self._matrix(rows) @ self.coefficients

    def estimate(self, subject, nearby):
        if not self.ready or not subject.get('coordinates'):
            return None
        area = subject['sqft']
        lot = subject.get('lot')
        # Require nearby physical support, alongside aggregate model accuracy.
        matched = sum(row['county'] == subject['county'] and .60 <= row['sqft'] / area <= 1.65
                      and (not self.detached or not lot or (.4 <= (row.get('lot') or 0) / lot <= 2.6))
                      for row in nearby)
        if matched < 6:
            return None
        base = float(self.np.exp(self._predict([subject])[0]))
        return {'base': base, 'residual_low': self.error_range[0], 'residual_high': self.error_range[1],
                'count': len(self.rows), 'validation_count': self.validation_count,
                'median_ape': round(self.median_error * 100, 1), 'large_error_fraction': self.large_error_fraction,
                'supported_neighbors': matched}
