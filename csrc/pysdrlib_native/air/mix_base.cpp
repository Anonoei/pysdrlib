// The air's mixing loops for any CPU of the platform: mix_loops.inl; and the helpers every build shares (mix.hpp)
#define HW_AIR_LOOPS generic
#define HW_AIR_TABLE air_generic
#include "air/mix_loops.inl"

namespace air {

Table::Table() {
    const double pi = 3.14159265358979323846;
    for (int p = 0; p <= PHASES; ++p) {
        const double f = double(p) / PHASES;
        for (int m = 1 - TAPS / 2; m <= TAPS / 2; ++m) {
            const double x = f - m;
            const double s = std::fabs(x) < 1e-12 ? 1.0 : std::sin(pi * x) / (pi * x);
            w[p][m + TAPS / 2 - 1] = float(s * (0.5 + 0.5 * std::cos(pi * x / (TAPS / 2 + 1))));
        }
    }
}

const Table& table() {
    static const Table t;
    return t;
}

Line line_of(const double* p) {
    Line l;
    for (int a = 0; a < 3; ++a) {
        l.c0[a] = (p[TX_POS + a] + p[TX_VEL + a] * p[BASE]) - (p[RX_POS + a] - p[RX_VEL + a] * p[PLACED]);
        l.c1[a] = p[TX_VEL + a] - p[RX_VEL + a];
    }
    return l;
}

Path path_at(const double* p, const Line& l, int64_t k) {
    Path r;
    r.t = p[ELAPSED] + double(k) / p[RATE];
    const double dx = l.c0[0] + l.c1[0] * r.t, dy = l.c0[1] + l.c1[1] * r.t, dz = l.c0[2] + l.c1[2] * r.t;
    r.dist = std::sqrt(dx * dx + dy * dy + dz * dz);
    r.tau = p[DELAY] + p[DELAY_RATE] * r.t + r.dist * (1.0 / p[LIGHT]);
    r.u = p[WALL_INDEX] + ((p[BASE] + r.t) - r.tau) * p[RATE_TX];
    return r;
}

void range(const double* p, int64_t n, double& lo, double& hi, bool& delayed) {
    const Line l = line_of(p);
    lo = INFINITY;
    hi = -INFINITY;
    delayed = p[DELAY] != 0.0 || p[DELAY_RATE] != 0.0;
    for (const int64_t k : {int64_t(0), n / 2, n - 1}) {
        const Path r = path_at(p, l, k);
        lo = std::min(lo, r.u);
        hi = std::max(hi, r.u);
        delayed = delayed || r.dist != 0.0;
    }
}

}  // namespace air
