import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lambda_function'))
import timetable


class TimetableTests(unittest.TestCase):
    def test_week_lists_gym_and_courses_from_the_photo(self):
        text = timetable.format_week()
        self.assertIn('Mattina\n• 07:00\n• 08:00', text)
        self.assertIn('Pranzo\n• 12:30\n• 13:30', text)
        self.assertIn('Sera\n• 18:15\n• 19:15', text)
        self.assertIn('📅 Lunedì\n• 13:00 GAG\n• 18:30 Functional Training', text)
        self.assertIn('📅 Venerdì\n• 12:30 Cross Training\n• 13:30 Mobility\n• 18:30 Functional Training', text)
        self.assertNotIn('Sab', text)
        courses_section = text.split('🧘 Sala corsi', 1)[1]
        self.assertTrue(all('·' not in line for line in courses_section.splitlines()))

    def test_live_timetable_formatting_and_helpers(self):
        self.assertEqual(timetable.parse_description_days('Mercoledì, Giovedì e Venerdì'), ('WED', 'THU', 'FRI'))
        self.assertEqual(timetable.parse_description_days('Lunedì'), ('MON',))
        self.assertEqual(timetable.parse_description_days(''), ())
        self.assertEqual(timetable.normalize_course_name('GAG'), 'GAG')
        self.assertEqual(timetable.normalize_course_name('CROSS TRAINING'), 'Cross Training')
        live = timetable.format_week(
            [['07:00', '08:00']],
            {'MON': [['13:00', '14:00', 'GAG']], 'FRI': [['13:30', '14:30', 'Mobility']]},
            updated_at='27/11/2026 12:00',
        )
        self.assertIn('Aggiornato dal portale il 27/11/2026 12:00', live)
        self.assertIn('📅 Venerdì\n• 13:30 Mobility', live)
        self.assertIn('📅 Martedì\n• Nessun corso', live)

    def test_parse_times_keeps_priority_order_and_rejects_unknown_slots(self):
        self.assertEqual(timetable.parse_times('12:30,07:00'), ['12:30', '07:00'])
        self.assertEqual(timetable.parse_times('08:00,13:30,19:15'), ['08:00', '13:30', '19:15'])
        self.assertEqual(timetable.parse_times('off'), [])
        for bad in ('', '09:00', '07:00,07:00', '07:00;12:30', None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                timetable.parse_times(bad)

    def test_parse_day(self):
        self.assertEqual(timetable.parse_day('mon'), 'MON')
        for bad in ('SAT', 'SUN', 'xx', None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                timetable.parse_day(bad)

    def test_set_day_copies_and_removes(self):
        prefs = timetable.set_day(None, 'MON', ['07:00', '12:30'])
        self.assertEqual(prefs, {'MON': [{'activity': 'gym', 'time': '07:00'}, {'activity': 'gym', 'time': '12:30'}]})
        other = timetable.set_day(prefs, 'WED', ['18:15'])
        self.assertNotIn('WED', prefs)
        self.assertEqual(timetable.set_day(other, 'MON', []), {'WED': other['WED']})

    def test_resolve_times_fallback_order_default_and_empty_days(self):
        prefs = timetable.set_day(None, 'MON', ['07:00', '12:30', '18:15'])
        self.assertEqual(timetable.resolve_times(prefs, '2026-11-23'), ['07:00', '12:30', '18:15'])  # lunedì
        self.assertEqual(timetable.resolve_times(prefs, '2026-11-24'), [])  # martedì senza preferenza: non prenota
        self.assertEqual(timetable.resolve_times({}, '2026-11-23', '18:15'), [])
        self.assertEqual(timetable.resolve_times(None, '2026-11-24', '18:15'), ['18:15'])  # nessuna pref: legacy
        self.assertEqual(timetable.resolve_times(None, '2026-11-24'), [])

    def test_data_is_consistent(self):
        self.assertEqual(set(timetable.COURSES), set(timetable.DAY_NAMES))
        self.assertTrue(set(timetable.DAY_NAMES) <= set(timetable.DAYS))
        for start, end in timetable.GYM_SLOTS:
            self.assertLess(start, end)
        for day, items in timetable.COURSES.items():
            self.assertEqual([i[0] for i in items], sorted(i[0] for i in items), day)
            for start, end, title in items:
                self.assertLess(start, end)
                self.assertTrue(title)
        self.assertLess(len(timetable.format_week()), 1000)  # un solo messaggio Telegram

    def test_input_variants(self):
        self.assertEqual(timetable.parse_times('OFF'), [])
        self.assertEqual(timetable.parse_day('Fri'), 'FRI')
        self.assertEqual(timetable.parse_times('7,12.30,1815'), ['07:00', '12:30', '18:15'])
        self.assertEqual(timetable.parse_day('Lunedì'), 'MON')
        self.assertEqual(timetable.parse_day('ven'), 'FRI')
        for bad in ('07:00,', ',07:00', '07:00, 12:30', '07:00-09:00', '9'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                timetable.parse_times(bad)

    def test_resolve_ignores_unknown_activities_and_malformed_entries(self):
        prefs = {'MON': [{'activity': 'course', 'time': '13:00'}, {'activity': 'gym', 'time': '07:00'}, {}]}
        self.assertEqual(timetable.resolve_times(prefs, '2026-11-23'), ['07:00'])

    def test_format_prefs(self):
        self.assertIn('orario predefinito', timetable.format_prefs(None))
        self.assertIn('non prenota', timetable.format_prefs({}))
        single = timetable.set_day(None, 'WED', ['18:15'])
        self.assertEqual(timetable.format_prefs(single), '• Mercoledì: 🌙 18:15')
        prefs = timetable.set_day(single, 'MON', ['07:00', '12:30'])
        self.assertEqual(
            timetable.format_prefs(prefs),
            '• Lunedì: 🌅 07:00 → 🍽️ 12:30\n• Mercoledì: 🌙 18:15\nℹ️ Se il primo orario è pieno, passo al successivo.',
        )


if __name__ == '__main__':
    unittest.main()
