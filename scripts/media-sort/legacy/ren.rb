
# (WEB|BDRip|BluRay|WEBRip|WEB-DL|DVDRip|HDTV).*264.*
Dir.entries('.').select do |entry|
    dir = File.join('.',entry)
    next if entry[0] == '_'
    if File.directory? dir and !(entry =='.' || entry == '..') #or entry.end_with? '.mp4' or entry.end_with? '.mkv'
        puts dir
        year = '0'
        Dir.entries(dir).select do |file|
            path = File.join(dir,file)
            if File.file? path
                year = path.scan(/[12][0-9]{3}/)
                if year.length > 0
                    year = year[0]
                    break
                end
            end
        end
        puts year
        if year.length == 4
            olddir = "#{dir}"
            year = '199x' if year.to_i >= 1990 && year.to_i <=1999
            year = '19xx' if year.to_i < 1990
			newdir = "_w#{year}/#{dir[2..]}"
            #newdir = dir.insert(-5,"#{year} ")
            #newdir.gsub!('.',' ')
            #newdir.gsub!('_',' ')
            #newdir[0] = '.'
            puts "Rename from #{olddir} to #{newdir}"
            File.rename olddir, newdir
        end
    end
end
