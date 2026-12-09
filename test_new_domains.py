import time
from stephano_solver import StephanoConundrum

def test_pentomino_tiling():
    """
    1. مسألة تعبئة الأشكال الهندسية (Pentominoes 6x10):
    تغطية رقعة 6x10 باستخدام 12 قطعة هندسية مختلفة (كل قطعة 5 مربعات) دون تداخل أو فراغات.
    إجمالي الأعمدة = 72 عموداً (12 اسم قطعة + 60 مربعاً على الرقعة).
    """
    print("--- 1. اختبار تعبئة الأشكال الهندسية (Pentominoes 6x10) ---")
    pieces = {
        "F": [(0,1), (0,2), (1,0), (1,1), (2,1)],
        "I": [(0,0), (0,1), (0,2), (0,3), (0,4)],
        "L": [(0,0), (1,0), (2,0), (3,0), (3,1)],
        "N": [(0,1), (1,0), (1,1), (2,0), (3,0)],
        "P": [(0,0), (0,1), (1,0), (1,1), (2,0)],
        "T": [(0,0), (0,1), (0,2), (1,1), (2,1)],
        "U": [(0,0), (0,2), (1,0), (1,1), (1,2)],
        "V": [(0,0), (1,0), (2,0), (2,1), (2,2)],
        "W": [(0,0), (1,0), (1,1), (2,1), (2,2)],
        "X": [(0,1), (1,0), (1,1), (1,2), (2,1)],
        "Y": [(0,1), (1,0), (1,1), (2,1), (3,1)],
        "Z": [(0,0), (0,1), (1,1), (2,1), (2,2)],
    }

    def get_orientations(shape):
        orientations = set()
        for flip in [False, True]:
            pts = [(-r if flip else r, c) for r, c in shape]
            for _ in range(4):
                pts = [(c, -r) for r, c in pts]
                min_r = min(r for r, c in pts)
                min_c = min(c for r, c in pts)
                norm = tuple(sorted((r - min_r, c - min_c) for r, c in pts))
                orientations.add(norm)
        return list(orientations)

    rows = []
    piece_names = list(pieces.keys())
    H, W = 6, 10

    for p_idx, name in enumerate(piece_names):
        for orient in get_orientations(pieces[name]):
            max_r = max(r for r, c in orient)
            max_c = max(c for r, c in orient)
            for r0 in range(H - max_r):
                for c0 in range(W - max_c):
                    # العمود 0..11 للقطعة، والعمود 12..71 لمربعات الرقعة
                    cols = [p_idx] + [12 + (r0 + r) * W + (c0 + c) for r, c in orient]
                    rows.append(cols)

    solver = StephanoConundrum(time_limit=10.0)
    res = solver.solve(rows, num_cols=72, mode="first")
    print(f"النتيجة: {'تم الحل بنجاح!' if res['solved'] else 'فشل'}")
    print(f"الزمن: {res['time']:.5f} ثانية | العقد المفحوصة: {res['nodes']}\n")


def test_airline_crew_scheduling():
    """
    2. مسألة جدولة طواقم الطيران بأقل تكلفة (Min-Cost Crew Pairing):
    لدينا 24 رحلة جوية يومية يجب تغطيتها بالكامل بأقل تكلفة رواتب ومبيت للطيارين.
    """
    print("--- 2. اختبار جدولة طواقم الطيران بأقل تكلفة ---")
    num_flights = 24
    # توليد جداول مناوبات محتملة (كل مناوبة تغطي 3 أو 4 رحلات متتابعة بتكلفة مختلفة)
    import random
    random.seed(42)
    pairings = []
    costs = []

    # ضمان وجود حل صالح بتقسيم الرحلات لمجموعات أساسية
    for i in range(0, num_flights, 3):
        pairings.append([i, i+1, i+2])
        costs.append(round(random.uniform(450, 600), 2))

    # إضافة 300 مناوبة متداخلة بتكاليف تنافسية لاختبار ذكاء التحسين
    for _ in range(300):
        k = random.choice([3, 4])
        flights = sorted(random.sample(range(num_flights), k))
        pairings.append(flights)
        costs.append(round(k * random.uniform(110, 175), 2))

    solver = StephanoConundrum(time_limit=10.0)
    res = solver.solve(pairings, num_cols=num_flights, mode="optimal", row_costs=costs)
    print(f"النتيجة: {'تم إيجاد الجدول الأمثل!' if res['solved'] else 'فشل'}")
    print(f"أقل تكلفة إجمالية: ${res['best_cost']:.2f} | عدد المناوبات المختارة: {len(res['solution'])}")
    print(f"الزمن: {res['time']:.5f} ثانية | العقد المفحوصة: {res['nodes']}\n")


if __name__ == "__main__":
    test_pentomino_tiling()
    test_airline_crew_scheduling()
