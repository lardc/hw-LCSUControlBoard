"""Подбор ПИД по ступенчатому отклику. Зависимости: numpy, scipy."""

import argparse
import math
from pathlib import Path

import numpy as np
from scipy.optimize import least_squares


def read_trace(path):
    samples = []
    with path.open(encoding="utf-8-sig") as stream:
        for line_number, line in enumerate(stream, 1):
            try:
                value = float(line.strip().replace(",", "."))
                if not math.isfinite(value):
                    raise ValueError
            except ValueError:
                raise ValueError(f"{path}, строка {line_number}: ожидается одно конечное число") from None
            samples.append(value)
    if not samples:
        raise ValueError(f"{path}: файл пуст")
    return np.array(samples)


def step_window(command):
    initial = command[0]
    span = np.max(np.abs(command - initial))
    if span == 0:
        raise ValueError("В сигнале воздействия нет ступени")

    # Допускаем небольшие колебания на исходном уровне и на полке.
    tolerance = 0.01 * span
    start = np.flatnonzero(np.abs(command - initial) > tolerance)[0]
    initial = np.median(command[:start])
    level = command[start]
    changes = np.flatnonzero(np.abs(command[start + 1:] - level) > tolerance)
    end = start + 1 + changes[0] if changes.size else command.size
    if end - start < 8:
        raise ValueError("На первой полке ступени нужно минимум 8 отсчётов")
    return start, end, float(np.median(command[start:end]) - initial)


def second_order_step(time, amplitude, tau, damping, delay):
    """Отклик K exp(-delay*s)/(tau²*s² + 2*damping*tau*s + 1)."""
    x = np.maximum(time - delay, 0) / tau
    if damping < 1 - 1e-7:
        rate = np.sqrt(1 - damping**2)
        decay = np.exp(-damping * x) * (
            np.cos(rate * x) + damping * x * np.sinc(rate * x / np.pi)
        )
    elif damping > 1 + 1e-7:
        fast = damping + np.sqrt(damping**2 - 1)
        slow = 1 / fast
        decay = (fast * np.exp(-slow * x) - slow * np.exp(-fast * x)) / (fast - slow)
    else:
        decay = np.exp(-x) * (1 + x)
    return amplitude * (1 - decay)


def fit_step(time, response):
    # Время при подгонке в отсчётах, амплитуда нормирована для численной устойчивости.
    scale = np.max(np.abs(response))
    if scale == 0:
        raise ValueError("На полке ступени измерение не изменилось")
    target = response / scale
    duration = time[-1]
    tail = float(np.median(target[-max(3, target.size // 5):]))
    direction = np.sign(tail) if abs(tail) >= 0.05 else np.sign(target[np.argmax(np.abs(target))])
    target *= direction

    def residual(parameters):
        return second_order_step(time, *parameters) - target

    # Несколько начальных точек уменьшают зависимость от локальных минимумов.
    candidates = []
    for tau_fraction in (0.10, 0.25, 0.60):
        for damping in (0.25, 0.75, 2.0):
            result = least_squares(
                residual,
                x0=(max(abs(tail), 0.1), max(0.11, duration * tau_fraction), damping, 0.25),
                bounds=((0, 0.1, 0.01, 0), (10, 10 * duration, 10, duration / 2)),
            )
            if result.success:
                candidates.append(result)
    if not candidates:
        raise ValueError("Оптимизатор не смог подобрать параметры модели")
    best = min(candidates, key=lambda result: result.cost)
    amplitude, tau, damping, delay = best.x
    return amplitude * scale * direction, tau, damping, delay, best


def positive_float(text):
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("ожидается положительное конечное число")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--set", dest="command", type=Path, default=Path("_set.csv"),
                        help="CSV с воздействием, по умолчанию _set.csv")
    parser.add_argument("--meas", type=Path, default=Path("_meas.csv"),
                        help="CSV с измерением, по умолчанию _meas.csv")
    parser.add_argument("--dt-us", type=positive_float, default=50.0,
                        help="шаг записанных отсчётов в мкс, по умолчанию 50")
    parser.add_argument("--tick-us", type=positive_float, default=50.0,
                        help="период тика регулятора в мкс, по умолчанию 50")
    parser.add_argument("--step-offset-us", type=float, default=0.0,
                        help="время фронта от последнего отсчёта исходного уровня, мкс")
    parser.add_argument("--open-loop", action="store_true",
                        help="рассчитать ПИД, считая --set прямым входом объекта")
    parser.add_argument("--lambda-us", type=positive_float,
                        help="желаемая постоянная времени замкнутого контура, мкс")
    args = parser.parse_args()
    if not 0 <= args.step_offset_us <= args.dt_us:
        parser.error("--step-offset-us должен быть от 0 до --dt-us")
    if args.lambda_us is not None and not args.open_loop:
        parser.error("--lambda-us применяется вместе с --open-loop")

    try:
        command = read_trace(args.command)
        measurement = read_trace(args.meas)
        if command.size != measurement.size:
            raise ValueError(f"Число отсчётов различается: {command.size} и {measurement.size}")
        start, end, step = step_window(command)
        baseline = float(np.median(measurement[:start]))
        response = measurement[start:end] - baseline
        time = np.arange(1, response.size + 1) - args.step_offset_us / args.dt_us
        amplitude, tau_samples, damping, delay_samples, fit = fit_step(time, response)
    except (OSError, ValueError) as error:
        parser.exit(2, f"Ошибка: {error}\n")

    dt = args.dt_us * 1e-6
    tau = tau_samples * dt
    delay = delay_samples * dt
    gain = amplitude / step
    model = second_order_step(time, amplitude, tau_samples, damping, delay_samples)
    residual = response - model
    rmse = np.sqrt(np.mean(residual**2))
    dynamic_range = np.max(np.abs(response))
    tail = np.median(measurement[end - max(3, response.size // 5):end])

    print("=== Входные данные ===")
    print(f"Отсчётов всего = {command.size}")
    print(f"Шаг записи = {args.dt_us:.8g} мкс")
    print(f"Строки полки = {start + 1}-{end} ({response.size} отсчётов)")
    print(f"Ступень du = {step:.8g}")
    print(f"Исходный уровень y = {baseline:.8g}")
    print(f"Медиана конца полки = {tail:.8g}")

    print("\n=== Модель второго порядка ===")
    print(f"K = {gain:.8g}")
    print(f"zeta = {damping:.8g}")
    print(f"tau = {tau * 1e6:.8g} мкс")
    print(f"Задержка = {delay * 1e6:.8g} мкс")
    print(f"RMSE = {rmse:.6g} ({100 * rmse / dynamic_range:.3g}% от пикового изменения y)")
    print(f"Максимальная |ошибка| = {np.max(np.abs(residual)):.6g}")

    notes = []
    if start == 1:
        notes.append("Исходный уровень y оценён по одному отсчёту.")
    if abs(model[-1] - amplitude) > 0.05 * abs(amplitude):
        notes.append("К концу полки модель ещё не установилась. Оценка K зависит от экстраполяции.")
    if not args.open_loop:
        notes.append("Для расчёта ПИД добавьте --open-loop, если воздействие подано прямо на объект.")
    if notes:
        print("\n=== Пояснения к подгонке ===")
        for note in notes:
            print(f"- {note}")

    if not args.open_loop:
        return
    if abs(amplitude) <= 0.05 * dynamic_range or np.any(fit.active_mask[:3]):
        parser.exit(2, "Ошибка: модель слабо определена по этому отклику.\n")

    # Прямой синтез: для цели exp(-delay*s)/(1 + lambda*s) получаем
    # C(s) = (tau²*s² + 2*damping*tau*s + 1)/(K*(1 + lambda*s - exp(-delay*s))).
    # Линеаризация exp(-delay*s) ≈ 1 - delay*s даёт параллельный ПИД.
    response_time = (args.lambda_us * 1e-6 if args.lambda_us is not None
                     else max(2 * tau, 2 * delay, 5 * dt))
    denominator = gain * (response_time + delay)
    ti = 2 * damping * tau
    td = tau**2 / ti
    kp = ti / denominator
    ki = 1 / denominator
    kd = tau**2 / denominator
    tick = args.tick_us * 1e-6

    print("\n=== Настройки расчёта ПИД ===")
    print("Входные данные интерпретируются как прямое воздействие на объект.")
    print(f"Желаемая постоянная времени lambda = {response_time * 1e6:.8g} мкс")
    print(f"Период тика регулятора = {args.tick_us:.8g} мкс")

    print("\n=== Непрерывные коэффициенты ПИД ===")
    print(f"Kp = {kp:.9g}\nKi = {ki:.9g}\nKd = {kd:.9g}")
    print(f"Ti = {ti * 1e6:.8g} мкс\nTd = {td * 1e6:.8g} мкс")

    print("\n=== Коэффициенты ПИД на тик ===")
    print(f"Kp_tick = {kp:.9g}\nKi_tick = {ki * tick:.9g}\nKd_tick = {kd / tick:.9g}")
    print(f"Td_tick = {td / tick:.9g} тика")

    print("\n=== Формы регулятора ===")
    print("Параллельная форма C(s) = Kp + Ki/s + Kd*s использует время в секундах.")
    print("Форма с постоянными времени имеет вид C(s) = Kp*(1 + 1/(Ti*s) + Td*s).")
    print("Td_tick используется для регистра времени Td.")
    print("Расчёт на каждом тике")
    print("  I += Ki_tick * e[k]")
    print("  D = Kd_tick * (e[k] - e[k-1])")
    print("  u = Kp_tick * e[k] + I + D")


if __name__ == "__main__":
    main()
